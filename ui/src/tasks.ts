import { api, streamTask } from "./api";
import type { TaskSnapshot } from "./types";

/**
 * 跟着一个后台任务走，直到它落地。
 *
 * ``TaskProgressBar`` 只负责画，这里负责"怎么知道新状态"。三条路径都必须能
 * 到达终点，否则界面会永远停在 60%：
 *
 * * SSE 正常：``done`` / ``cancelled`` / ``error`` 事件直接带终止快照；
 * * SSE 断了（服务重启、代理超时）：再 ``GET /api/tasks/{id}`` 补一次；
 * * 连补一次也失败：把 ``null`` 交给调用方，让它显示一句人话而不是静默。
 *
 * ``onSettled`` 只可能被调用一次——取消、卸载、正常结束都走同一个闸门。
 */

export interface FollowHandlers {
  /** 每次快照变化（含终止那一次）都会调用。 */
  onSnapshot?: (snapshot: TaskSnapshot) => void;
  /** 任务落地。``null`` 表示拿不到最终状态。 */
  onSettled: (snapshot: TaskSnapshot | null) => void;
}

const TERMINAL = new Set(["done", "cancelled", "error"]);

export function followTask(taskId: string, handlers: FollowHandlers): () => void {
  let settled = false;
  let detach: (() => void) | null = null;

  const finish = (snapshot: TaskSnapshot | null) => {
    if (settled) return;
    settled = true;
    detach?.();
    handlers.onSettled(snapshot);
  };

  const refetch = () => {
    void api
      .get<{ ok: boolean; task: TaskSnapshot }>(`/api/tasks/${encodeURIComponent(taskId)}`)
      .then((payload) => {
        if (payload?.task) handlers.onSnapshot?.(payload.task);
        finish(payload?.task ?? null);
      })
      .catch(() => finish(null));
  };

  detach = streamTask(taskId, {
    onEvent: (_event, raw) => {
      const snapshot = raw as TaskSnapshot;
      if (!snapshot || typeof snapshot.state !== "string") return;
      handlers.onSnapshot?.(snapshot);
      if (TERMINAL.has(snapshot.state)) finish(snapshot);
    },
    onClose: () => {
      // 服务端在终止事件之后就会关流，所以走到这里说明"没收到终止事件"。
      if (!settled) refetch();
    },
    onError: () => {
      if (!settled) refetch();
    },
  });

  return () => {
    settled = true;
    detach?.();
  };
}
