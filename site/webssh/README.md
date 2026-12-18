# Skyline 云主机 Web SSH

这是独立的 Skyline 扩展。沿用 Skyline APIServer 的 FastAPI 和 Skyline Console 的云主机菜单。两个项目均默认关闭该功能。选择 Web SSH 时浏览器只提交云主机 UUID，菜单中的 VNC 继续使用 Nova 远程控制台。

## 连接流程

1. 前端使用本地打包的 @xterm/xterm 和 @xterm/addon-fit。浏览器以当前 Skyline 登录会话向 /api/openstack/skyline/api/v1/compute/web-ssh/{uuid}/sessions 发出 POST。请求带 X-Auth-Token 与 X-Skyline-Action（值为 open-web-ssh），请求体为空。
2. API 核对管理员角色、创建人、项目、区域、镜像、密钥对、Nova 实例和所属 Neutron 端口。管理员只能进入当前项目内自己创建、且明确授权的虚拟机。未授权返回 403，实例或端口未运行返回 409。
3. 同源 WebSocket 路径为 /api/openstack/skyline/api/v1/compute/web-ssh/{uuid}/ws。首帧发送 30 秒内有效的一次性票据和终端尺寸。票据以摘要文件实现单机多进程共享，不出现在 URL 中。WS 单独验证 Skyline JWT、撤销状态和云端授权。
4. 后端为系统 OpenSSH 分配伪终端。SSH 只能通过预配置的 Unix 套接字连接指定的云主机。systemd 在对应网络命名空间内转发到固定内网 IP 的 22 端口。该转发器不提供 HTTP 接口。私钥由 systemd 注入，不进入前端。浏览器和服务器之间使用二进制终端数据和 JSON 控制帧。
5. 收到远端终端输出后才显示已连接。每台实例最多两路会话，空闲 15 分钟或累计一小时断开。每 10 秒检查登录撤销和到期，每分钟重新校验云端授权。只记录会话元数据，不记录键盘输入和终端输出。

## 站点启用条件

- 需要匹配版本的两个 fork、Ubuntu OpenSSH 客户端、netcat-openbsd、systemd-socket-proxyd 和支持 WebSocket 的 Uvicorn。隔离测试采用 wsproto 1.3.2、Uvicorn 0.30.1。AsyncSSH 仅用于隔离测试端。
- 在生产入口启用 HTTPS 和 WSS。当前单机示例只允许通过 SSH 隧道访问 127.0.0.1。不要将后端 WebSocket 端口单独暴露给公网。
- 以 SKYLINE_WEBSSH_ENABLED=1 构建 site/build.py 及关联的 Console，部署生成的静态目录。将 nginx.conf.example 示例包含进当前 Skyline server 块并检查 nginx 配置。保留现有认证与 noVNC 规则。
- 在 /etc/skyline/webssh/{UUID}/ 中准备由 root 管理的四个文件。identity 是专用私钥，known_hosts 以实例 UUID 作为主机别名，后接经过可信渠道核验的主机公钥。禁止未经核验直接信任首次扫描结果。connection.env 只含一行 DESTINATION=192.0.2.42:22，部署时必须替换为该实例已经核验的固定 IP。binding.json 需要以下字段，示例仅用于说明格式。

~~~json
{
  "id": "11111111-2222-4333-8444-555555555555",
  "region": "RegionOne",
  "project_id": "PROJECT_ID",
  "user_id": "OWNER_ID",
  "created": "2026-01-30T00:00:00Z",
  "image_id": "GLANCE_IMAGE_ID",
  "key_name": "example-ssh-key",
  "username": "ubuntu",
  "port_id": "33333333-2222-4333-8444-555555555555",
  "address": "192.0.2.42"
}
~~~

- 按实际租户网络调整两个 systemd 模板，确认 NetworkNamespacePath 内有正确的管理端口，启用对应 UUID 的 socket。按 skyline-apiserver.conf.example 注入匹配凭据和白名单来源。每个 UUID 必须独立绑定，重装或端口改变后应重新核验。不要从浏览器读取目标主机、端口、命令、私钥或跳板参数。
- 来宾系统必须已安装对应公钥并启动 SSH。安全组只允许管理端固定来源访问 TCP 22。若需要撤回能力，停用对应套接字及转发进程、撤销绑定并重启 API 以断开已有终端，再移除专用安全组规则。关闭两个项目的功能开关即可恢复原菜单。

## 隔离验收

在临时 Python 环境中安装 fastapi、uvicorn、wsproto 和 asyncssh，测试用密钥每次临时生成。运行 python3 site/webssh/test_access.py 检查票据、身份、端口绑定等限制。运行 python3 site/webssh/test_endpoint.py 只在回环地址 19847 启动测试端。测试环境模拟 Skyline 身份和云端资源，后端使用真实 OpenSSH，来宾端仅支持 whoami、size、exit 三种固定应答，不运行系统命令。测试脚本和示例凭据不进入线上运行目录。
