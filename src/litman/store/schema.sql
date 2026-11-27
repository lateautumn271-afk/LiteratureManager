-- LM-PS-003 冻结 DDL · PS003_SCHEMA/2（v2 基线；v1 见 tests/fixtures/schema_v1.sql）
-- 7 张业务表 + CONTRACT §3.2 的 runtime_fact。全部 STRICT。
-- v2 相对 v1 的偏离逐条见 _stage_a/PS003_SCHEMA_V2_ERRATUM.md §2（D1–D10）。
-- 本文件不得单方面放宽：任何与 PS003_SCHEMA.md（=v2）的偏离都视为缺陷。

CREATE TABLE import_batch(
 batch_id TEXT PRIMARY KEY, source_path TEXT NOT NULL,
 queue_sha256 TEXT NOT NULL CHECK(length(queue_sha256)=64),
 queue_schema TEXT NOT NULL CHECK(queue_schema='lm.queue.v1'),
 authoritative INTEGER NOT NULL CHECK(authoritative=0),
 imported_at TEXT NOT NULL,
 UNIQUE(queue_sha256,source_path)) STRICT;

CREATE TABLE import_event(
 event_id INTEGER PRIMARY KEY AUTOINCREMENT,
 batch_id TEXT NOT NULL REFERENCES import_batch(batch_id),
 item_id TEXT NOT NULL, doi_key TEXT, reason_code TEXT, first_seen_item_id TEXT,
 disposition TEXT NOT NULL CHECK(disposition IN
   ('ACCEPTED','DUP_IN_BATCH','DUP_IN_HISTORY','INVALID')),
 state_effect TEXT NOT NULL CHECK(state_effect IN ('CREATED_QUEUED','NO_IDENTITY')),
 recorded_at TEXT NOT NULL, UNIQUE(batch_id,item_id),
 CHECK((disposition='INVALID')=(doi_key IS NULL)),
 CHECK((disposition='INVALID')=(reason_code IS NOT NULL)),
 CHECK((disposition IN ('ACCEPTED','DUP_IN_HISTORY'))=(state_effect='CREATED_QUEUED')),
 CHECK((disposition IN ('DUP_IN_BATCH','DUP_IN_HISTORY'))=(first_seen_item_id IS NOT NULL))) STRICT;

CREATE TABLE doi_identity(
 doi_key TEXT PRIMARY KEY, first_seen_item_id TEXT NOT NULL,
 first_seen_batch_id TEXT NOT NULL REFERENCES import_batch(batch_id), created_at TEXT NOT NULL,
 CHECK(length(doi_key) BETWEEN 7 AND 255), CHECK(doi_key=lower(doi_key)),
 CHECK(instr(doi_key,' ')=0 AND instr(doi_key,char(9))=0)) STRICT;

CREATE TABLE task(
 task_id INTEGER PRIMARY KEY AUTOINCREMENT,
 doi_key TEXT NOT NULL UNIQUE REFERENCES doi_identity(doi_key),
 state TEXT NOT NULL CHECK(state IN ('QUEUED','CLAIMED','FETCHED','VERIFIED','REJECTED')),
 claimed_by TEXT, origin_batch_id TEXT NOT NULL REFERENCES import_batch(batch_id),
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 -- D5（勘误 §2）：QUEUED 与 REJECTED 都不要求 claimed_by，使"未领取任务被否决"可表达
 CHECK(state IN ('QUEUED','REJECTED') OR claimed_by IS NOT NULL),
 CHECK(claimed_by IS NULL OR length(claimed_by) BETWEEN 3 AND 96)) STRICT;

CREATE TABLE artifact(
 artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
 task_id INTEGER NOT NULL REFERENCES task(task_id),
 rel_path TEXT NOT NULL, sha256 TEXT NOT NULL, byte_size INTEGER NOT NULL CHECK(byte_size>0),
 created_at TEXT NOT NULL, UNIQUE(task_id,artifact_id),
 CHECK(instr(rel_path,':')=0), CHECK(instr(rel_path,'\')=0),
 CHECK(substr(rel_path,1,1)<>'/'), CHECK(rel_path NOT GLOB '*..*')) STRICT;

CREATE TABLE evidence(
 evidence_id INTEGER PRIMARY KEY AUTOINCREMENT,
 task_id INTEGER NOT NULL, artifact_id INTEGER NOT NULL,
 claimant TEXT NOT NULL, verifier TEXT NOT NULL,
 basis TEXT NOT NULL CHECK(basis IN ('DOI_RESOLVE','CONTENT_MATCH','HASH_REPRODUCE')),
 observed_sha256 TEXT NOT NULL, verified_at TEXT NOT NULL,
 -- D3（勘误 §2）：更正走新行并显式指向被更正的那一行；NULL = 首发
 supersedes_evidence_id INTEGER REFERENCES evidence(evidence_id),
 CHECK(verifier<>claimant),
 -- D7（勘误 §2 / F-01）：显式空白集合，不是单参数 trim（单参数只剥空格）
 CHECK(verifier = trim(verifier, char(9)||char(10)||char(11)||char(12)||char(13)||' ')),
 CHECK(lower(trim(verifier, char(9)||char(10)||char(11)||char(12)||char(13)||' '))<>'system'),
 CHECK(length(trim(verifier)) BETWEEN 3 AND 96),
 FOREIGN KEY(task_id,artifact_id) REFERENCES artifact(task_id,artifact_id)) STRICT;

CREATE TABLE state_transition(
 transition_id INTEGER PRIMARY KEY AUTOINCREMENT,
 task_id INTEGER NOT NULL REFERENCES task(task_id),
 from_state TEXT NOT NULL, to_state TEXT NOT NULL, actor TEXT NOT NULL,
 reason_code TEXT, evidence_id INTEGER REFERENCES evidence(evidence_id),
 at TEXT NOT NULL, CHECK(from_state<>to_state)) STRICT;

-- CONTRACT §3.2 运行时事实（缺任一键 → E_RUNTIME_FACT_MISSING）
CREATE TABLE runtime_fact(
 key TEXT PRIMARY KEY, value TEXT NOT NULL, recorded_at TEXT NOT NULL) STRICT;

-- ---------------------------------------------------------------------------
-- 触发器（PS003_SCHEMA.md §3；RAISE(ABORT,'E_*') 的文本即错误码）
-- ---------------------------------------------------------------------------

-- trg_task_ins_queued：初始态必须是 QUEUED（N01）
CREATE TRIGGER trg_task_ins_queued BEFORE INSERT ON task
WHEN NEW.state<>'QUEUED'
BEGIN SELECT RAISE(ABORT,'E_INITIAL_STATE'); END;

-- trg_trans_matrix：§4.1 穷举表，17 拒 5 码分流（N02）
CREATE TRIGGER trg_trans_matrix BEFORE INSERT ON state_transition
BEGIN
  SELECT RAISE(ABORT,'E_TRANSITION_NOT_ALLOWED')
    WHERE NEW.from_state NOT IN ('QUEUED','CLAIMED','FETCHED','VERIFIED','REJECTED')
       OR NEW.to_state   NOT IN ('QUEUED','CLAIMED','FETCHED','VERIFIED','REJECTED');
  -- VERIFIED 行 5 格全为 E_ABSORBING（含自环），故先于自环判定；与 EXPECTATIONS 逐格一致
  SELECT RAISE(ABORT,'E_ABSORBING') WHERE NEW.from_state='VERIFIED';
  SELECT RAISE(ABORT,'E_SELF_TRANSITION') WHERE NEW.from_state=NEW.to_state;
  SELECT RAISE(ABORT,'E_SKIP')
    WHERE (NEW.from_state='QUEUED'  AND NEW.to_state='VERIFIED')
       OR (NEW.from_state='CLAIMED' AND NEW.to_state='VERIFIED')
       OR (NEW.from_state='REJECTED' AND NEW.to_state IN ('CLAIMED','FETCHED','VERIFIED'));
  SELECT RAISE(ABORT,'E_BACKWARD')
    WHERE NEW.from_state='FETCHED' AND NEW.to_state IN ('QUEUED','CLAIMED');
  SELECT RAISE(ABORT,'E_TRANSITION_NOT_ALLOWED')
    WHERE NEW.from_state='QUEUED' AND NEW.to_state='FETCHED';
END;

-- trg_trans_from_matches：from 必须是 task 的当前态
CREATE TRIGGER trg_trans_from_matches BEFORE INSERT ON state_transition
WHEN NEW.from_state IS NOT (SELECT state FROM task WHERE task_id=NEW.task_id)
BEGIN SELECT RAISE(ABORT,'E_FROM_MISMATCH'); END;

-- trg_trans_needs_evidence：到 VERIFIED 必须有合规证据且写入 evidence_id（N03/EV-06）
-- 合规 = C1 同任务产物 + C2 observed=artifact.sha256 + C3 verifier<>claimant 且非 system + C4 verifier<>claimed_by
-- 注意 WHEN 里的 from_state='FETCHED'：本触发器只对**合法**边 e 生效，非法边一律留给 trg_trans_matrix。
-- 再加 from 与 task 当前态相等的门槛，使本触发器与 trg_trans_from_matches 的命中域互斥：
-- 错误码不依赖 SQLite 的触发器求值顺序（J12.10）。
CREATE TRIGGER trg_trans_needs_evidence BEFORE INSERT ON state_transition
WHEN NEW.from_state='FETCHED' AND NEW.to_state='VERIFIED'
 AND NEW.from_state IS (SELECT state FROM task WHERE task_id=NEW.task_id) AND (
  NEW.evidence_id IS NULL OR NOT EXISTS(
    SELECT 1 FROM evidence e
      JOIN artifact a ON a.artifact_id=e.artifact_id AND a.task_id=e.task_id
      JOIN task t     ON t.task_id=e.task_id
    WHERE e.evidence_id=NEW.evidence_id
      AND e.task_id=NEW.task_id
      AND e.observed_sha256=a.sha256
      AND e.verifier<>e.claimant
      AND lower(trim(e.verifier))<>'system'
      AND e.verifier<>t.claimed_by))
BEGIN SELECT RAISE(ABORT,'E_NO_EVIDENCE'); END;

-- trg_trans_reason：涉 REJECTED 必须有 reason；c/f 两条边要求固定 reason（§4.2）
-- 只对"合法边 + from 与当前态相等"生效：非法边的码稳定为 trg_trans_matrix，
-- from 不符的码稳定为 trg_trans_from_matches，三者命中域互斥。
CREATE TRIGGER trg_trans_reason BEFORE INSERT ON state_transition
WHEN NEW.from_state IS (SELECT state FROM task WHERE task_id=NEW.task_id)
BEGIN
  SELECT RAISE(ABORT,'E_REASON_REQUIRED')
    WHERE (NEW.to_state='REJECTED' AND NEW.reason_code IS NULL
           AND NEW.from_state IN ('QUEUED','CLAIMED','FETCHED'))
       OR (NEW.from_state='CLAIMED' AND NEW.to_state='QUEUED'
           AND NEW.reason_code IS NOT 'LEASE_RELEASED' AND NEW.reason_code IS NOT 'LEASE_EXPIRED')
       OR (NEW.from_state='REJECTED' AND NEW.to_state='QUEUED'
           AND NEW.reason_code IS NOT 'REOPEN');
END;

-- D6（勘误 §2 / H3）：无主体或伪主体的转移一律拒；裸 SQL 也拒（actor 列 NOT NULL 挡不住 ''）。
CREATE TRIGGER trg_trans_actor BEFORE INSERT ON state_transition
BEGIN
  SELECT RAISE(ABORT,'E_ACTOR_REQUIRED') WHERE trim(NEW.actor)='';
  SELECT RAISE(ABORT,'E_ACTOR_REQUIRED')
   WHERE NEW.to_state='REJECTED'
     AND NOT (NEW.actor GLOB 'worker:?*' OR NEW.actor GLOB 'human:?*'
              OR NEW.actor GLOB 'import:?*');
END;

-- trg_task_upd_logged：改态前必须已有"最后一条 = (旧态→新态)"的日志行（I4）
CREATE TRIGGER trg_task_upd_logged BEFORE UPDATE ON task
WHEN NEW.state<>OLD.state AND NOT EXISTS(
  SELECT 1 FROM state_transition st
   WHERE st.task_id=NEW.task_id AND st.from_state=OLD.state AND st.to_state=NEW.state
     AND st.transition_id=(SELECT max(transition_id) FROM state_transition WHERE task_id=NEW.task_id))
BEGIN SELECT RAISE(ABORT,'E_STATE_WRITE_UNLOGGED'); END;

-- D10（勘误 §2 / J-2）：claimed_by 只在领取时随 state→CLAIMED 一起落值；
-- 其余任何"态不变却改 claimed_by"的写法一律拒（否则 C4 可被静默抹掉）。
-- 与 trg_task_upd_logged 的命中域互斥（此处要求 NEW.state=OLD.state），错误码不依赖触发器求值顺序。
-- D10-R1：删去原触发器中针对 CLAIMED 状态的豁免条件。该豁免使 CLAIMED 态成为盲区——
--   领取后静默改写 claimed_by 既不产生日志、也不被拒，随后可伪造 claimant 骗过 C4。
--   合法领取/释放/重试都会改变 state，已被此处的 state 相等条件排除，故无需额外豁免。
CREATE TRIGGER trg_task_claimed_by_lease BEFORE UPDATE ON task
WHEN NEW.claimed_by IS NOT OLD.claimed_by
 AND NEW.state = OLD.state
BEGIN SELECT RAISE(ABORT,'E_CLAIMED_BY_FORGED'); END;

-- trg_frozen_upd：身份任意列、task 的身份列、日志表不可改（append-only）
CREATE TRIGGER trg_frozen_identity BEFORE UPDATE ON doi_identity
BEGIN SELECT RAISE(ABORT,'E_IMMUTABLE'); END;

CREATE TRIGGER trg_frozen_task BEFORE UPDATE ON task
WHEN NEW.task_id<>OLD.task_id OR NEW.doi_key<>OLD.doi_key
  OR NEW.created_at<>OLD.created_at OR NEW.origin_batch_id<>OLD.origin_batch_id
BEGIN SELECT RAISE(ABORT,'E_IMMUTABLE'); END;

CREATE TRIGGER trg_frozen_transition BEFORE UPDATE ON state_transition
BEGIN SELECT RAISE(ABORT,'E_IMMUTABLE'); END;

-- trg_identity_ins_once：重复键在 BEFORE INSERT 阶段即拒（N07；REPLACE 也拦得住）
CREATE TRIGGER trg_identity_ins_once BEFORE INSERT ON doi_identity
WHEN EXISTS(SELECT 1 FROM doi_identity WHERE doi_key=NEW.doi_key)
BEGIN SELECT RAISE(ABORT,'E_DUP_IDENTITY'); END;

-- trg_evidence_hash：observed_sha256 必须等于该产物登记哈希（N05）
CREATE TRIGGER trg_evidence_hash BEFORE INSERT ON evidence
WHEN NEW.observed_sha256 <> (SELECT sha256 FROM artifact
                              WHERE artifact_id=NEW.artifact_id AND task_id=NEW.task_id)
BEGIN SELECT RAISE(ABORT,'E_HASH_MISMATCH'); END;

-- trg_evidence_indep：核验方不得是领取方（N06 第三子情形）
CREATE TRIGGER trg_evidence_indep BEFORE INSERT ON evidence
WHEN NEW.verifier = (SELECT claimed_by FROM task WHERE task_id=NEW.task_id)
BEGIN SELECT RAISE(ABORT,'E_SELF_VERIFY'); END;

-- D1（勘误 §2 / H1）：证据行不可改。**无 WHEN**：等值 UPDATE 也拒，
-- 否则"先改成相同值、再改"的两步讨论会被重新打开。
CREATE TRIGGER trg_evidence_immutable BEFORE UPDATE ON evidence
BEGIN SELECT RAISE(ABORT,'E_IMMUTABLE'); END;

-- D2（勘误 §2 / H1）：挡 INSERT OR REPLACE 的隐式删除（REPLACE 的删除阶段不触发 DELETE 触发器，N07 同陷阱）。
-- 必须在**冲突解析之前**命中，故放在 BEFORE INSERT。
CREATE TRIGGER trg_evidence_ins_once BEFORE INSERT ON evidence
WHEN EXISTS(SELECT 1 FROM evidence WHERE evidence_id=NEW.evidence_id)
BEGIN SELECT RAISE(ABORT,'E_IMMUTABLE'); END;

-- D4（勘误 §2 / H1）：更正链完整性 —— 引用必须是同任务的已存在行，且不得分叉
-- （一条证据只能被更正一次；否则"有效证据"会变成集合，审计无法判定哪条生效）。
CREATE TRIGGER trg_evidence_supersede BEFORE INSERT ON evidence
WHEN NEW.supersedes_evidence_id IS NOT NULL
BEGIN SELECT RAISE(ABORT,'E_SUPERSEDE_CONFLICT') WHERE
  NOT EXISTS(SELECT 1 FROM evidence s WHERE s.evidence_id=NEW.supersedes_evidence_id
                AND s.task_id=NEW.task_id)
  OR EXISTS(SELECT 1 FROM evidence c WHERE c.supersedes_evidence_id=NEW.supersedes_evidence_id); END;

-- trg_no_delete：六张审计表禁删（SCHEMA §3 一行覆盖六表，物理上需六个触发器）
CREATE TRIGGER trg_no_delete_doi_identity BEFORE DELETE ON doi_identity
BEGIN SELECT RAISE(ABORT,'E_DELETE_FORBIDDEN'); END;
CREATE TRIGGER trg_no_delete_task BEFORE DELETE ON task
BEGIN SELECT RAISE(ABORT,'E_DELETE_FORBIDDEN'); END;
CREATE TRIGGER trg_no_delete_artifact BEFORE DELETE ON artifact
BEGIN SELECT RAISE(ABORT,'E_DELETE_FORBIDDEN'); END;
CREATE TRIGGER trg_no_delete_evidence BEFORE DELETE ON evidence
BEGIN SELECT RAISE(ABORT,'E_DELETE_FORBIDDEN'); END;
CREATE TRIGGER trg_no_delete_state_transition BEFORE DELETE ON state_transition
BEGIN SELECT RAISE(ABORT,'E_DELETE_FORBIDDEN'); END;
CREATE TRIGGER trg_no_delete_import_event BEFORE DELETE ON import_event
BEGIN SELECT RAISE(ABORT,'E_DELETE_FORBIDDEN'); END;

-- ---------------------------------------------------------------------------
-- [PERF] 非语义索引：不改变任何约束、不参与冻结合同判定
-- ---------------------------------------------------------------------------
CREATE INDEX idx_trans_task ON state_transition(task_id, transition_id);
CREATE INDEX idx_event_doi  ON import_event(doi_key, event_id);
CREATE INDEX idx_evidence_task ON evidence(task_id);
