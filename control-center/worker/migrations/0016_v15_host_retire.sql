-- 「排空删除」一键下线：DRAIN/RESUME 发布时向所属 Worker 下发 RETIRE_HOST 主机动作命令。
-- 标准下线动作由 Worker 在目标主机执行：停 Root Workspace 自动拉起（docker restart policy）、
-- 停 Qrun Only / NPU Collector 自动拉起（npu-collector.service）、docker stop root-workspace。
-- DELETE 强门禁额外要求目标主机的主机动作已 APPLIED，否则返回 HOST_RETIRE_PENDING / HOST_RETIRE_FAILED。
DROP INDEX IF EXISTS idx_command_pending;
DROP INDEX IF EXISTS idx_command_op;
ALTER TABLE commands RENAME TO commands_v3;
CREATE TABLE commands (
  ordinal INTEGER PRIMARY KEY AUTOINCREMENT, cmd_id TEXT NOT NULL UNIQUE, worker_id TEXT NOT NULL,
  cmd_type TEXT NOT NULL CHECK(cmd_type IN ('MOVE_UP','SYNC_CONFIG','SWAP_WORKFLOW','RETIRE_HOST')),
  op_id TEXT, payload_json TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('PENDING','ACKED','APPLIED','PARTIAL_APPLIED','NOOP','CONFLICT','FAILED','EXPIRED')),
  created_by TEXT NOT NULL, created_at INTEGER NOT NULL, acked_at INTEGER, finished_at INTEGER,
  result_json TEXT, error_msg TEXT
);
INSERT INTO commands(ordinal,cmd_id,worker_id,cmd_type,op_id,payload_json,status,created_by,created_at,acked_at,finished_at,result_json,error_msg)
  SELECT ordinal,cmd_id,worker_id,cmd_type,op_id,payload_json,status,created_by,created_at,acked_at,finished_at,result_json,error_msg
  FROM commands_v3;
DROP TABLE commands_v3;
CREATE INDEX idx_command_pending ON commands(worker_id,status,ordinal);
CREATE INDEX idx_command_op ON commands(op_id);

-- 每台主机最近一次「主机下线/恢复」动作的状态；DELETE 门禁按 host_id 读取。
CREATE TABLE host_retire_states (
  host_id TEXT PRIMARY KEY,
  worker_id TEXT NOT NULL CHECK (worker_id IN ('blue','yellow')),
  pool_name TEXT NOT NULL,
  cmd_id TEXT,
  status TEXT NOT NULL CHECK (status IN ('PENDING','APPLIED','FAILED')),
  detail_json TEXT,
  requested_by TEXT NOT NULL,
  requested_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX idx_host_retire_worker ON host_retire_states(worker_id,pool_name);
