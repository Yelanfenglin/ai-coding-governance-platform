-- A0a 迁移 0003：授权修复。
-- 0001 的按表 GRANT 清单只把 assignment_leases 给了 dispatcher，
-- 但 claim 需要 control_api 写 execution lease，否则 WSS claim 直接
-- permission denied（真实容器已复现）。

grant select, insert, update on control.assignment_leases to control_api;
