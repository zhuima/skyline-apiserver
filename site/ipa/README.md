# Skyline 的 IPA 装机日志扩展

自定义代码运行在管控端。Ironic Python Agent（IPA）由目标机在装机期间临时启动。Ironic 将 IPA 日志归档写到管控机后，扩展从中提取有明确证据的装机事件，补入 Skyline 的装机详情。**写盘时页面可能先看到 Ironic 步骤，IPA 明细在归档到达后才出现。** 本组件无法给出实时写盘百分比。

## 代码路径

下表中管控服务的系统路径在本仓库的 `site/rootfs/` 下。浏览器侧的 JS 在配套 Console 仓库。

| 顺序 | 文件 | 作用 |
| --- | --- | --- |
| 1 | [skyline-ipa-archive.path](../rootfs/etc/systemd/system/skyline-ipa-archive.path) 和 [.service](../rootfs/etc/systemd/system/skyline-ipa-archive.service) | 监听 `/var/log/ironic/deploy` 目录。出现变动后运行一次快照任务 |
| 2 | [ipa_archive.py](../rootfs/usr/local/lib/ironic-events/ipa_archive.py) | 只读取归档内的 `journal`，限制大小和权限，按允许的消息模式提取步骤，不把原始日志发给浏览器 |
| 3 | [ipa_feed.py](../rootfs/usr/local/lib/ironic-events/ipa_feed.py) | 筛选最近 24 小时内的归档，最多选取 16 份、输出 160 条记录，去重并写入 `/run/skyline-ipa-archive/events.json` |
| 4 | [collector.py](../rootfs/usr/local/lib/ironic-events/collector.py) | `archive_records()` 按节点 UUID、步骤开始与 IPA 退出时间匹配，合并进 `/run/ironic-events/events.json` |
| 5 | [site_deployment_history.py](../rootfs/usr/local/lib/skyline-power/site_deployment_history.py) | 过滤和去重，写入 MariaDB 的 `skyline_ops.deployment_events`。中继目录有相应读取代码 |
| 6 | [relay.py](../rootfs/opt/openstack-web-preview/relay.py)、[log-entry.js](https://github.com/zhuima/skyline-console/blob/master/site/console/log-entry.js)、[skyline-deploy-status.js](https://github.com/zhuima/skyline-console/blob/master/site/console/skyline-deploy-status.js) | 校验管理员权限，查询最近一次部署，将来源为“IPA 归档”的明细展示在对应步骤 |

查询路径为 `GET /api/openstack/regionone/ironic/site-events?deployment=<Ironic节点UUID>`，请求使用有权限的 `X-Auth-Token`。这是本站 Skyline 管理中继的扩展接口。响应的 `events[]` 包含 `source`、`node`、`time`、`step`、`message` 等字段，明细归入 `write_image` 和 `prepare_instance_boot`。其他步骤由 Ironic 和交付验收等来源提供。

## 在隔离环境验证

在 APIServer 仓库根目录执行以下命令，使用 Linux 或 WSL 和 Python 3.10+。测试仅使用合成归档和模拟数据库，不连接 BMC、Ironic 或 MariaDB。

```bash
export PYTHONPATH=site/rootfs/usr/local/lib/ironic-events:site/rootfs/usr/local/lib/skyline-power
python3 -B site/tests/test_ipa_archive.py -v
```

三个专项测试覆盖白名单解析与去重、按步骤和节点隔离并模拟持久化、拒绝越界路径或可被其他用户写入的归档。

## 部署前核对

- 将 [ironic.conf.example](ironic.conf.example) 中的选项合并到 Ironic 现有 `[agent]` 配置。成功装机也要保留日志时用 `deploy_logs_collect = always`。必须使用本地归档路径。示例只包含相关选项。
- 按[部署说明](../README.md)准备 MariaDB、系统用户、服务和权限。快照单元使用 `ironic` 用户和 `os-web-baremetal` 组。`ironic-events.service` 读取 Ironic 日志和快照，`skyline-deployment-archive.service` 负责存储。
- 只读检查可用 `systemctl status skyline-ipa-archive.path skyline-ipa-archive.service ironic-events.service skyline-deployment-archive.service`。监听器应等待目录变化，单次任务成功退出后显示 `inactive (dead)` 是正常现象。快照在 `/run` 下，历史查询依赖 MariaDB。请勿提交原始部署日志、私钥或运行快照。
- 若遇到“有步骤但没有 IPA 明细”，先确认本次归档已生成且包含 journal，再核对快照更新时间、节点 UUID、Ironic 步骤时间范围和部署归档服务。只有命中规则的事件会展示。

## 启动文件

目标机使用 OpenStack 官方 IPA。仓库只提供 [Debian stable/2026.1 预构建产物](https://tarballs.openstack.org/ironic-python-agent/dib/files/) 的参考摘要。对已命名为 `ipa.kernel` 和 `ipa.initramfs` 的文件，在它们所在目录运行 `sha256sum -c /path/to/site/ipa/ipa.sha256`。上游分支文件会更新，替换前请核对版本及摘要。

- [IPA 官方文档](https://docs.openstack.org/ironic-python-agent/2026.1/)
- [Ironic 部署日志](https://docs.openstack.org/ironic/2026.1/admin/troubleshooting.html)
- [Ironic 代理配置](https://docs.openstack.org/ironic/2026.1/configuration/config.html#agent)
- [IPA 启动镜像](https://docs.openstack.org/ironic/2026.1/install/deploy-ramdisk.html)
