# Skyline 裸机管理后端

本目录提供独立 Ironic 环境需要的管理中继、Redfish、资产补采、日志、电源、交付验收和构建工具。配套 [Console 仓库](https://github.com/zhuima/skyline-console/tree/master/site) 提供浏览器界面。

## 构建与验证

以下命令从本仓库根目录执行。Linux 和 Python 3.10+ 即可组装目录。测试需要 FastAPI、requests、PyYAML、urllib3。测试不会操作真实设备。

```bash
# 单独构建后端
python3 -B site/build.py --out site/build/api
python3 -B site/test.py

# 可选，使用同级目录的配套 Console 构建完整示例
python3 -B site/build.py --console ../skyline-console --out site/build/example
```

输出中的 `skyline_apiserver/` 是需要配合本版本 Python 环境使用的程序包，`rootfs/` 是服务与配置布局，`offline/` 是离线恢复工具。配套前端生成在 `rootfs/opt/skyline/console/`。构建会补齐 Redfish 安装脚本依赖的 systemd 文件和同步工具副本。命令不会安装软件、创建账号、改数据库或启用任何服务。已存在的输出目录不会被覆盖。

## 启用和配置

- FastAPI 的启动设备快照和后台预热仅在 `SKYLINE_BAREMETAL_ENABLED=1` 时注册。示例 [systemd 单元](rootfs/etc/systemd/system/skyline-apiserver.service) 已设置该变量。快照接口校验有效的 Skyline 会话及与其一致的 Keystone 请求令牌。管理中继还会检查管理员权限。普通接口保留上游的请求头认证。
- 网络目录查询复用原有系统会话和客户端 IP。缺少 Neutron、连接超时或扩展目录无效时，跳过网络功能，让其余服务仍可登录。
- `config/site.example.json` 使用文档地址、示例设备编号、UUID、序列号和合成指纹。将模板复制到两个仓库以外的受限目录，核对每个目标的 BMC、序列号、硬件与节点 UUID、SSH 主机公钥指纹。`nodeN_number` 为五位设备编号字符串，配合 `node_prefix` 生成示例节点名。节点删除重建后应重新核实身份和授权，不要把历史验收凭据直接移给新节点。`legacy_acceptance_time` 仅用于匹配特定历史记录。
- 模板示例包含一台管理节点和三台目标节点。管理节点受保护。增强资产采集直接从 Ironic 发现 Redfish 节点，不依赖模板中的设备编号。请按实际环境核对授权列表、服务目录、角色、Region、存储和端口。
- 站点参数不接受凭据。请另行配置随机会话密钥、Keystone 服务密码、Ironic 访问凭据、证书指纹与单次验收材料。禁用默认密钥和所有占位内容。不要提交渲染后的文件。配置与日志中不得记录访问令牌、私钥、原始装机参数或登录密码。

```bash
# 示例路径，输入和输出都放在源码目录外
python3 -B site/build.py --console ../skyline-console \
  --profile "$HOME/.config/skyline/site.local.json" \
  --out "$HOME/skyline-build/review"
```

## 代码和运行依赖

| 功能 | 入口 |
| --- | --- |
| 启动设备快照、预热与失效 | [site_boot.py](../skyline_apiserver/site_boot.py)，通过 Ironic API 保存至节点 `extra.boot_device_snapshot` |
| Keystone 管理员校验与独立 Ironic 中继 | [relay.py](rootfs/opt/openstack-web-preview/relay.py) 和 [Nginx 配置](rootfs/etc/skyline/nginx.conf) |
| BMC 控制台代理 | [bridge.py](rootfs/opt/skyline/bmc/bridge.py) 和 [虚拟主机配置](rootfs/etc/skyline/bmc.conf) |
| Redfish 发现、录入和摘要巡检 | [同步和巡检插件](rootfs/root/ironic-redfish-sync/) |
| CPU、内存、存储和网卡明细 | [资产补采](rootfs/usr/local/lib/skyline-inventory/) |
| 安装日志、IPA 解析和步骤关联 | [IPA 配置与测试](ipa/README.md)、[事件采集](rootfs/usr/local/lib/ironic-events/) |
| 电源操作、启动监测、部署历史 | [归档服务](rootfs/usr/local/lib/skyline-power/) 和 [数据库结构](db/) |
| 首次启动与登录核验 | [交付验收](rootfs/usr/local/lib/skyline-delivery/) |

运行需要单独准备 Keystone、Ironic/Bifrost、可选的 Neutron、Nginx、Gunicorn、MariaDB 及客户端、systemd、OpenSSH 和 ipmitool。`config/skyline-venv.txt` 记录适配基线的依赖版本，安装本分支请先核对项目根目录的 `requirements.txt`。仓库不包含数据库记录、运行日志、虚拟环境和启动镜像。

### 全局 Redfish 硬件采集

[采集服务](rootfs/etc/systemd/system/skyline-inventory.service)通过 Bifrost 查询 Ironic 中的 Redfish 节点。每轮结束约 1 分钟后重新检查。首次发现、摘要变化或距上次完整快照 6 小时时访问 BMC，最多并发 3 台。仅处理空闲的 `manageable`、`available`、`active` 节点。跳过维护、受保护、退役、已有任务和身份冲突的设备。此任务只读 Redfish，并通过 Ironic API 更新 `extra.hardware_inventory`。不会触发 IPA、SSH、开关机或配置状态变更。

1. 部署 `/root/ironic-redfish-sync/redfish_sync.py`、`/usr/local/lib/skyline-inventory/{parts,refresh}.py` 及对应的 service、timer。使用本机 Bifrost 配置。显式配置与环境相符的管理端保护地址。
2. 每台 BMC 按[模板](config/bmc-credential.json.example)配置 `/etc/ironic-redfish-sync/credentials/<BMC-IP>.json`，由 root 所有，权限 0600。使用核验过的 SHA-256 证书指纹或受信 CA。仅在网页录入密码不会创建此文件。已有 `targets.json` 中的 SN 会额外校验，节点清单来自 Ironic。不要为启用采集改写自动登记文件。
3. 单元默认仅放行回环。通过 `systemctl edit skyline-inventory.service` 在 `[Service]` 下为实际带外网段添加 `IPAddressAllow=`，多个网段可分行。应用层继续按每个 BMC 的独立凭据校验。支持使用私有 IPv4 的 HTTPS 443 端点。按硬件资源结构解析，要求单机箱、可识别的存储和网卡成员。不同厂商先验证。
4. 用下列命令预览已到期的节点，核对结果后启用定时任务。直接运行脚本的预览不经过 systemd 网络限制，限在受信管控机上执行。需要立即检查所有符合条件的节点时可在预览命令后加 `--force`，只有显式加 `--apply` 才会写入。

```bash
/opt/stack/bifrost/bin/python -IB /usr/local/lib/skyline-inventory/refresh.py
systemctl daemon-reload
systemctl enable --now skyline-inventory.timer
systemctl start skyline-inventory.service
journalctl -u skyline-inventory.service -n 20 --no-pager
```

用 [Ironic 节点查询](https://docs.openstack.org/api-ref/baremetal/) `GET /v1/nodes/{uuid}?fields=extra,provision_state` 查看快照。

- `collected_at` 为部件采集时间。关机时 BMC 报告零 CPU 或内存，`collection_status=waiting_for_power` 会保留旧时间和明细。检测到开机后自动重试。
- `storage_status=controller_unavailable` 表示 BMC 明确报告控制器不可用。此时只统计本次机箱可识别的磁盘，历史盘和卷单独保存在 `previous_storage`，不可将空卷列表解释成没有 RAID。约 15 分钟后重试。
- 其它采集错误保留旧快照，按节点退避约 15 分钟。缺少受信凭据、重复地址或身份不一致时核对服务日志。自动发现的范围仅限硬件采集，BMC 控制台登录和装机验收授权独立配置。

### 恢复顺序

1. 在隔离环境准备服务账号及目录权限。核对 [systemd 单元](rootfs/etc/systemd/system/) 的 User、Group、LoadCredential 和工作路径。控制台与各管理服务默认仅绑定回环地址。
2. 将 `config/skyline.yaml.example`、`relay.json.example`、`targets.json.example` 和 `bmc-credential.json.example` 分别作为 `/etc/skyline/skyline.yaml`、`/etc/openstack-web-preview/relay.json`、`/etc/ironic-redfish-sync/targets.json` 和 `/etc/ironic-redfish-sync/credentials/<BMC-IP>.json` 的模板。Redfish 同步还需本地 Bifrost 连接配置。按服务用户设置最小读取权限。
3. 在测试 MariaDB 中依次审阅 `db/schema.sql`、`db/boot_schema.sql` 和 `db/deploy_schema.sql`。涉及数据库、用户及 socket 授权，操作历史保存在 `skyline_ops`。APIServer 自己的元数据存储由 Skyline 配置决定。
4. 单独验证身份、只读列表与日志查询再启用管理操作。`ironic-redfish-sync.service` 会执行写操作。巡检注册脚本会改动 Ironic 的插件入口及配置，版本检查只接受 `35.2.1.dev22`。其他版本需要先验证兼容性。
5. 单次交付验收读取 `/etc/skyline-acceptance/<节点 UUID>/` 中的 `identity`、`known_hosts` 及 `approval.json`，仅允许指定账号和任务时间。目标机需有可供核验的 `/var/lib/skyline-acceptance/first-boot.json`。历史验收与实时就绪状态分开显示。
