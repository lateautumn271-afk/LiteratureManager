/** 设置：Agent、MCP、来源、下载器。 */
/** `GET /api/agents` —— 一个 Agent 引擎（内置预设或用户自定义）。 */
export interface AgentEngine {
  id: string;
  name: string;
  preset: string;
  builtin: boolean;
  /** 用户显式配置的命令；空表示"交给 PATH 探测"。 */
  command: string;
  /** PATH 上探测到的路径；内置预设才有。 */
  detected_command: string;
  effective_command: string;
  installed: boolean;
  args: string[];
  env: Record<string, string>;
  cwd: string;
  enabled: boolean;
  is_default: boolean;
  /** 该引擎习惯用哪个环境变量重定位配置目录（仅内置预设）。 */
  env_hint: string;
}
export interface AgentPreset {
  id: string;
  name: string;
  env_hint: string;
}
export interface AgentsPayload {
  ok: boolean;
  default_agent_id: string;
  agents: AgentEngine[];
  presets: AgentPreset[];
  legacy: { codebuddy_cli_path: string; codebuddy_config_dir: string };
}
/** 提交给 `POST /api/agents` 的最小载荷。 */
export interface AgentDraft {
  id: string;
  name: string;
  preset?: string;
  command: string;
  args: string[];
  env: Array<{ key: string; value: string }>;
  cwd: string;
  enabled?: boolean;
}
export interface SourceEnv {
  name: string;
  present: boolean;
  /** Declared as required (as opposed to an equivalent alias or a knob). */
  required: boolean;
  /** This exact name is why the source cannot run — the only case worth warning. */
  missing: boolean;
}
export interface SourceEntry {
  name: string;
  display_name: string;
  version: string;
  description: string;
  kind: "builtin" | "custom" | "last_resort";
  enabled: boolean;
  effective_enabled: boolean;
  last_resort: boolean;
  required_env: string[];
  optional_env: string[];
  missing_env: string[];
  order_index: number;
  plugin_path: string;
  load_error: string;
  needs_validation: boolean;
  env: SourceEnv[];
}
export interface RuntimeConfig {
  workflow_mode: "two-stage" | "unattended";
  proxy_url: string | null;
  proxy_has_credentials: boolean;
  prefetch_concurrency: number;
  prefetch_min: number;
  prefetch_max: number;
  temp_max_bytes: number;
}
export interface SourcesPayload {
  ok: boolean;
  sources: SourceEntry[];
  last_resort: string[];
  runtime: RuntimeConfig;
  config_path: string;
  env_refreshed?: boolean;
  env_refreshed_names?: string[];
}
/** 一个 MCP 工具的摘要（只用于设置页展示，真正的 schema 在服务端）。 */
export interface McpToolSummary {
  name: string;
  title: string;
  description: string;
  readonly: boolean;
}
/**
 * `GET /api/mcp/config` —— 只读：报告 `.mcp.json` 现状和"将会写入"的配置。
 *
 * `config_ok: false` 表示用户手改坏了这个文件；后端**不会**覆盖它，
 * `config_error` / `config_detail` 是原样交回的原因。
 */
export interface McpConfigPayload {
  ok: boolean;
  server_name: string;
  server: { command: string; args: string[]; env?: Record<string, string> };
  config_path: string;
  config_relative: string;
  config_exists: boolean;
  config_ok: boolean;
  config_error?: string;
  config_detail?: string;
  merged_ok: boolean;
  server_names: string[];
  /** 可直接粘贴进任意客户端的完整 JSON（保留用户已有的其他 server）。 */
  config_json: string;
  mcpServers: Record<
    string,
    { command: string; args: string[]; env?: Record<string, string> }
  >;
  tool_count: number;
  tools: McpToolSummary[];
  protocol_versions: string[];
  transport: string;
}
/** 一个外部下载器条目（内置预设与自定义项同形）。 */
export interface DownloaderEntry {
  id: string;
  name: string;
  kind: "aria2_rpc" | "cli";
  /** `aria2_rpc` 专用：只接受回环地址。 */
  endpoint: string;
  /** 只填**环境变量名**，绝不存明文密钥。 */
  rpc_secret_env: string;
  executable: string;
  args: string[];
  env: Record<string, string>;
  enabled: boolean;
  builtin: boolean;
  /** 本机探测到的可执行文件（`cli`）；`aria2_rpc` 不探测。 */
  resolved_executable?: string;
  detected?: boolean;
  is_default?: boolean;
}
/** `GET /api/downloaders` 与其余四个动词共用的读视图。 */
export interface DownloadersView {
  ok: boolean;
  enabled: boolean;
  default_id: string;
  min_mb: number;
  downloaders: DownloaderEntry[];
}
/** `POST /api/downloaders/{id}/test`：只探测连通性，绝不发真实下载任务。 */
export interface DownloaderTestResult {
  ok: boolean;
  id?: string;
  kind?: string;
  version?: string;
  enabled_features?: string[];
  executable?: string;
  elapsed_ms?: number;
  error?: string;
  detail?: string;
  /**
   * V4.3.1-W43B：`aria2_rpc` 专用的两个**布尔**探针。
   *
   * 服务端只回布尔、绝不回密钥值。两者组合出三种不同的排查路径：
   * 未配置变量名 / 配了但环境里没读到 / 读到了但被 Motrix 拒绝。
   */
  secret_env_configured?: boolean;
  secret_env_present?: boolean;
}
