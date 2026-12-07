# 云上传真机冒烟（Cloud Smoke）

`scripts/cloud_smoke.py` 用于在真实天翼账号上验证 v0.48.0 起的纯 Python 云上传/列版本/下载链路。脚本只读/上传用户指定文件，不修改服务端配置，也不打印 cookie 或 access token。

## 准备

1. 浏览器登录 <https://cloud.189.cn>，从开发者工具复制 `Cookie` 请求头（需包含 `BDUSS`、`STOKEN` 等）。
2. 不要提交 cookie；建议只放在当前 shell 环境变量或 0600 文件中：

```bash
export FREEDECKCY_COOKIE='...'
# 或
install -m 600 /dev/null /tmp/freedeckcy-cookie
# 写入后：
python3 scripts/cloud_smoke.py check --cookie-file /tmp/freedeckcy-cookie
```

## 用法

```bash
# 1. 校验登录/sessionKey（只输出脱敏字段）
python3 scripts/cloud_smoke.py check

# 2. 列云端目录
python3 scripts/cloud_smoke.py list --folder freedeckCYCloudSaves

# 3. 上传一个测试压缩包
python3 scripts/cloud_smoke.py upload --file /tmp/freedeckcy-smoke.7z --folder freedeckCYCloudSaves

# 4. 下载刚上传的文件（file_id 从 list 输出读取）
python3 scripts/cloud_smoke.py download --file-id 1234567890 --output /tmp/freedeckcy-smoke-download.7z

# 5. 对比 Node 旧实现（需 Node >= 18）
python3 scripts/cloud_smoke.py check --impl node
```

`make cloud-smoke` 等价于 `python3 scripts/cloud_smoke.py --help`。

## 实现选择

- 默认 `FREEDECKCY_CLOUD_IMPL=auto`：纯 Python 优先，Python 模块不可用时回退 Node。
- `--impl python`：强制纯 Python，适合验证无 node 包。
- `--impl node`：旧 Node 实现，需要系统/内置 node。
- 默认 Release（v0.48.0+）不包含 node，因此 `--impl node` 只在本地带 node 的构建或系统 node 环境可用。

## 验收建议

1. `check` 成功，且 `access_token_present` / `session_key_present` 为 true；
2. `upload` 返回的 `file_name`、`file_size`、`slice_md5`/`sliceMd5` 与本地文件一致；
3. `list` 能看到刚上传文件，`file_id` 稳定；
4. `download` 落盘后 `sha256sum` 与原文件一致；
5. 再用 `--impl node` 走一遍，结果字段一致。

> 脚本不会自动删除云端文件；测试文件请自行在网盘清理。
