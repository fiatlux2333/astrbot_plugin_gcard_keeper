# 群名片守护 (astrbot_plugin_gcard_keeper)

✨ 基于 AstrBot 的一个插件 ✨

为你的 QQ 群守护群名片：检测成员名片变更并通知、保护机器人自己的名片不被改、按正则规则恢复违规名片，并将指定成员的名片锁定为固定值。还支持**通用模式**——任何成员的群昵称被修改时自动恢复为旧值。

> **群名片，从不被轻易篡改。**

## 🔌 兼容性

- AstrBot：`>=4.26.5,<5`
- 消息平台：`aiocqhttp`

## 📖 介绍

这是一个从 [koishi-plugin-gcard-keeper](https://github.com/Koishi-Plugin/gcard-keeper) 移植到 AstrBot 的群名片守护插件。插件支持：

- 群名片变更通知（原群 / 指定群 / 私聊三种目标）
- 机器人名片保护（启动时恢复 + 被改后自动恢复）
- 违规名片恢复（命中正则则自动改回旧名片；同群可配置多条规则）
- 成员名片锁定（将指定成员名片固定为期望值，被改即恢复）
- **通用名片恢复**（任何成员的群昵称被修改时自动恢复为旧值）
- **定时轮询检测**（notice 事件丢失时的兜底方案）

仅依赖 AstrBot 自带的 OneBot 适配器，无需安装任何第三方运行库。

## 💿 安装

### 通过 AstrBot 插件市场安装（推荐）

1. 在 AstrBot WebUI 中打开插件市场
2. 搜索 `astrbot_plugin_gcard_keeper` 或 `群名片守护`
3. 点击安装并启用

### 手动安装

1. 克隆仓库到 AstrBot 插件目录：

```
cd AstrBot/data/plugins
git clone https://github.com/fiatlux2333/astrbot_plugin_gcard_keeper
```

2. 重启 AstrBot，在插件管理中启用插件

> 本插件无第三方运行时依赖（仅使用 `astrbot.api`），无需执行 `pip install`。

> **改配置后请重载插件**，配置在插件初始化时解析一次，热改配置不会自动生效。

## ⚙️ 配置

在 AstrBot WebUI 的插件配置页面进行配置：

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| `notification` | str | `""` | 名片变更通知目标；留空关闭，支持 `original`、`guild:群号`、`private:QQ号` |
| `notification_message` | str | 见下方 | 通知消息模板，支持 `{userName}`、`{userId}`、`{guildName}`、`{guildId}`、`{oldCard}`、`{newCard}` |
| `bot_nickname` | str | `""` | 机器人固定群名片 |
| `revert_on_ready` | bool | `false` | 插件加载后恢复机器人名片 |
| `revert_on_update` | bool | `false` | 机器人名片被修改后自动恢复 |
| `revert_forbidden` | bool | `false` | 恢复命中违规规则的成员名片（机器人须为群管理员/群主） |
| `revert_exclude_guilds` | list | `[]` | 名片恢复排除群号（机器人恢复、通用成员恢复与定时轮询均跳过） |
| `forbidden_keywords` | list | `[]` | 违规名片规则列表，每条含 `guild_id` 与 `pattern`；同一群可配多条，任一命中即恢复 |
| `revert_protected` | bool | `false` | 将「保护成员」的群名片锁定为指定值（机器人须为群管理员/群主） |
| `protected_members` | list | `[]` | 保护成员列表，每条含 `guild_id`、`user_id`、`card` |
| `revert_all_member_cards` | bool | `false` | 任何成员的群昵称被修改时自动恢复为旧值（机器人须为群管理员/群主） |
| `poll_enabled` | bool | `false` | 定时轮询检测名片变更（notice 事件丢失时的兜底方案） |
| `poll_interval` | int | `300` | 轮询间隔秒数，最小 30 |
| `poll_guilds` | list | `[]` | 轮询的群号列表，仅检查当前账号仍加入的群；留空则轮询所有已加入群 |

`notification_message` 默认模板：

```
群:{guildName}({guildId})
用户:{userName}({userId})
名片:{newCard}({oldCard})
```

## 🎁 配置示例

插件为事件驱动，无需指令，全部通过配置生效。以下是各功能的完整配置示例。

### 通知群名片变更

```json
{
  "notification": "original",
  "notification_message": "群 {guildName} 内 {userName} 把名片从 {oldCard} 改成了 {newCard}"
}
```

- `original`：通知发回名片被修改的群
- `guild:123456`：固定发到群 `123456`
- `private:10001`：私聊发给 QQ `10001`

### 保护机器人名片

```json
{
  "bot_nickname": "小助手",
  "revert_on_ready": true,
  "revert_on_update": true,
  "revert_exclude_guilds": ["999888"]
}
```

### 恢复违规名片

```json
{
  "revert_forbidden": true,
  "forbidden_keywords": [
    { "guild_id": "123456", "pattern": "(广告|引流|加微信)" },
    { "guild_id": "123456", "pattern": "(?i)色情" }
  ]
}
```

成员名片命中对应群的**任一**正则时，自动改回改动前的旧名片。同一群可配置多条规则。

### 锁定成员名片

```json
{
  "revert_protected": true,
  "protected_members": [
    { "guild_id": "123456", "user_id": "10001", "card": "小明" },
    { "guild_id": "123456", "user_id": "10002", "card": "小红" }
  ]
}
```

保护列表中成员的群名片被改成非期望值时，自动恢复成配置中的 `card`。该恢复**优先于**违规名片恢复和通用恢复，三者同时命中时以锁定值为准。

### 通用名片恢复

```json
{
  "revert_all_member_cards": true,
  "revert_exclude_guilds": ["999888"]
}
```

开启后，任何群成员（机器人除外）的群昵称被修改时，自动恢复为改动前的旧名片。优先级：**成员锁定 > 通用恢复 > 违规恢复**。

### 定时轮询检测

```json
{
  "poll_enabled": true,
  "poll_interval": 300,
  "poll_guilds": ["123456", "789012"]
}
```

作为 `group_card` notice 事件丢失时的**兜底方案**：启动后先建立名片基线，再每隔 `poll_interval` 秒主动拉取群成员列表，对比名片变化并触发恢复。`poll_guilds` 留空则轮询机器人所在的全部群。

每轮都会先查询当前账号的群列表，再与 `poll_guilds` 取交集并排除 `revert_exclude_guilds`。配置中残留的已退群群号会自动跳过，同一缺失状态只提示一次。收到机器人自身退群/被踢通知后，立即停止该群后续轮询并清理基线；收到重新入群通知后可恢复轮询，并重新建立基线。多账号分别按各自的群列表筛选。

若重新入群通知丢失，退群满 5 分钟后，后续轮询、重连或该群的名片通知会触发自身成员身份复核；同一账号、同一群每 5 分钟最多复核一次。复核使用 `get_group_member_info(no_cache=True)`，只有返回的群号、账号和成员角色都有效时，才解除暂停并重新建立基线；失败继续保持暂停，仅记录调试日志。轮询间隔大于 5 分钟时，复核随下一个轮询周期进行；未开启轮询时可由重连或名片通知触发。

群列表查询期间新收到的通知和新写入的基线会被保留，避免较早的查询结果清掉新状态；退群前尚未返回的成员列表结果和错误，也不会用于重新入群后的状态。

如果成员接口明确返回 `AUTHORITY_FAIL` / `0x899`，该群会进入退避：从 30 分钟或配置间隔中较大者起步（上限 6 小时），连续失败时加倍等待，到期后的下一轮再重试。首次告警、重复失败仅记调试日志，成功后恢复正常轮询。此错误本身不能区分已退群和接口权限不足，插件不会仅凭该错误永久删除群配置。其他群继续正常轮询。若退群通知丢失且协议端群列表仍有残留，请将该群加入 `revert_exclude_guilds`，或关闭已不需要的轮询。

如果已经不需要轮询，请设置 `poll_enabled: false` 并重载插件。**仅将 `poll_guilds` 清空会变成轮询全部已加入群，不等于关闭。**

> 首次轮询只建立缓存不触发恢复，避免启动时把所有名片都“恢复”一遍。轮询检测到的变化和 notice 事件走**同一套恢复逻辑**（保护 > 通用 > 违规）。

## ⚠️ 注意事项

1. **权限要求**：启用「通用名片恢复」「违规名片恢复」或「成员名片锁定」时，机器人必须是对应群的**管理员或群主**，否则无法为他人修改名片。权限不足时恢复会被跳过，并在日志打印一次 `群 xxx 的机器人身份为 'member'（非管理员/群主）…` 的警告，方便排查。
2. **事件未送达的兜底**：若 `group_card` 通知事件因协议端/网络原因丢失，单靠事件驱动不会恢复。此时请开启 `poll_enabled`，插件会主动拉取成员列表对比名片变化并触发恢复。
3. **平台限制**：插件仅支持 `aiocqhttp` 适配器（OneBot 协议），其余平台不生效。
4. **正则格式**：`forbidden_keywords` 的 `pattern` 为 Python 正则表达式；同一群可配置多条，任一命中即恢复。无效正则会在加载时被忽略并记录错误，不影响其他规则运行。
5. **优先级**：成员名片锁定 > 通用名片恢复 > 违规名片恢复。若某成员既在保护列表、新名片又命中违规正则，以锁定值为准，不会重复触发后续恢复。
6. **多 Bot 环境**：插件按账号独立路由，每个 Bot 实例拥有独立的恢复锁与名片基线缓存，避免并发重复恢复。
7. **轮询开销**：定时轮询会调用 `get_group_member_list`，大群（数百人）可能增加协议端压力。建议 `poll_interval` 不低于 60 秒，或用 `poll_guilds` 限定只轮询关键群。
8. **配置热更新**：在 WebUI 修改配置后，请在插件管理中**重载插件**，新配置才会生效。

## 🛠️ 技术实现

- 直接在 aiocqhttp 上注册原生 `bot.on_notice()` 回调接收 `notice.group_card`、自身 `group_decrease` / `group_increase` 事件（绕过 AstrBot 消息管线：notice 被转成空消息后会在唤醒检查阶段被丢弃）
- 定时轮询（`poll_enabled`）作为 notice 事件丢失的兜底：`asyncio.create_task` 启动后台循环，启动后先建基线，再每隔 `poll_interval` 秒调 `get_group_member_list` 对比缓存
- 启动时通过 `on_platform_loaded` 与 `bot.on_websocket_connection` 钩子恢复机器人名片
- notice 与 poll 共用加锁的名片缓存，处理结束后统一写入恢复目标/新名片，避免双通道重复通知
- 检查机器人权限时调用 `get_group_member_info(no_cache=True)`，避免拿到缓存旧角色
- 使用 `asyncio.Lock` 为每个 Bot 实例提供独立的恢复锁；`terminate` 时取消全部轮询任务
- 重连复用同一账号的 keeper，并限频复核退群标记；卸载后的旧回调不再创建轮询任务
- 通知侧缓存群名称，避免每次变更都全量拉取群列表
- 配置项经 `PluginSettings` 统一解析，同群多条违规正则均保留；编译期收集无效正则并在 `initialize` 钩子统一报错

本地回归验证（无需额外依赖）：`python3 -m unittest discover -s tests -v`。

## 📝 功能特性

- 🔔 **变更通知** - 群名片被改动时，按配置发到原群、指定群或私聊
- 🤖 **机器人保护** - 固定机器人群名片，启动时与被改后自动恢复
- 🚫 **违规恢复** - 命中正则的违规名片自动改回旧值（同群支持多规则）
- 🔒 **成员锁定** - 将指定成员名片锁死为期望值，被改即恢复
- 🔄 **通用恢复** - 任何成员群昵称被修改时自动恢复为旧值
- ⏱️ **定时轮询** - notice 事件丢失时兜底检测，定期拉取成员列表对比名片变化
- ⚡ **多 Bot 路由** - 适配多账号环境，每账号独立恢复锁与缓存
- 🧩 **零依赖** - 仅依赖 AstrBot 自带能力，开箱即用

## 📄 许可证

本项目继承原插件的许可证，基于 [GNU Affero General Public License v3.0](LICENSE) 发布。

## ❤ 致谢

- [koishi-plugin-gcard-keeper](https://github.com/Koishi-Plugin/gcard-keeper) - 原始项目，由 [Koishi-Plugin](https://github.com/Koishi-Plugin) 开发
- [AstrBot](https://github.com/AstrBotDevs/AstrBot) - 优秀的机器人框架

## 📮 反馈与建议

如有问题或建议，欢迎提交 Issue 或 Pull Request！
