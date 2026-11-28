# 插件和渠道开发指南

从仓库根目录运行服务或测试。架构决策、领域术语和贡献流程分别见 [ADR-0007](adr/0007-multi-channel-plugin-architecture.md)、[术语表](../GLOSSARY.md)和[贡献指南](../CONTRIBUTING.md)。

## 四层架构与选型

| 层 | 职责 | 什么时候用 |
| --- | --- | --- |
| Channel | 平台认证、事件接收、白名单、消息收发、重连和能力声明 | 需要接入飞书、企业微信等新的聊天入口 |
| Plugin | 宿主进程内的确定性命令、消息钩子和生命周期扩展 | 需要加一个 `/ping`，或让多个 Channel 共用一段消息处理逻辑 |
| MCP | 通过结构化接口向隔离运行的 `agy` 暴露工具和数据 | 需要让 Assistant 查询知识库或创建 Proactive Job，例如 `wechat-kb` 和 `agy-scheduler` |
| Skill | 写在 Assistant 工作区里的行为说明和工作流程 | 需要教 Assistant 何时调用已有工具，或怎样完成早报等多步任务 |

Channel 将平台事件转换为 `InboundMessage`。QQ 将事件交给 `AssistantRouter`，Telegram 在现有 `TelegramBot` 消息入口调用同一个 `PluginManager`。各个 `session_key` 对应独立的 Session，长期 Memory、Daily Logs 和 Knowledge Base 由同一个 Assistant 共享。

## 插件生命周期与调度

1. `PluginManager` 在发现阶段注册插件和 `@plugin_command` 命令。`startup(ctx: PluginContext)` 按优先级调用异步 `on_load(ctx: PluginContext) -> None`。`PluginContext` 提供 `settings`、`channel_registry`、`service`、`agy_runner`、`scheduler`、`router` 和 `logger`。`service`、`agy_runner`、`scheduler` 和 `router` 可以为空，使用前应检查。
2. 消息进入时，路由先尝试分发命令。命令方法接收 `(msg: InboundMessage, arg: str, ctx: PluginContext)`，异步返回 `PluginResult | str | None`。`arg` 是命令后的文本，无参数时为 `""`。命令未终止传播时，继续调用 `on_message(msg: InboundMessage, ctx: PluginContext) -> PluginResult | None`，然后按结果决定是否进入原有路由。
3. `shutdown()` 按启动优先级的反序调用仍启用的插件的异步 `on_unload() -> None`。需要释放的客户端或任务引用可由插件在 `on_load` 保存。

`priority` 数值越小越先执行，同值按注册顺序执行。插件名必须非空且唯一。命令名会去掉前导 `/`、去除首尾空白并转成小写。同名命令由排序最靠前的启用插件占用，每次只调用一个处理器。占用者在启动失败后被禁用时，管理器重建命令表，让下一位启用的插件接管。一次调用失败时继续走消息钩子或原有路由。

| 返回值 | 调度行为 |
| --- | --- |
| `None` 或 `PluginResult(handled=False)` | 继续传播，忽略回复字段 |
| 命令返回 `str` | 转成 `PluginResult(reply_text=...)`，默认已处理并停止传播 |
| `PluginResult(handled=True, stop_propagation=True)` | 使用该结果并结束本条消息的后续调度 |
| `PluginResult(handled=True, stop_propagation=False)` | 命令结果可先回复，再进入消息钩子。钩子继续按优先级执行，管理器最终返回最后一个已处理的结果，遇到停止传播的结果则立即返回该结果 |

`PluginResult` 的 `handled` 和 `stop_propagation` 默认都为 `True`，`reply_text` 和 `reply` 默认都为 `None`。只需文本时填 `reply_text`。需要 `parse_mode` 或指定回复哪条消息时，使用 `reply=OutboundMessage(...)`。两者同时存在时优先使用 `reply`。`AssistantRouter` 始终向入站 `msg.session_key` 发送插件回复，Telegram 原生入口支持 `reply.session_key`。

目录导入、入口点加载、构造和注册的异常会被记录并隔离。`on_load` 抛出异常会禁用该插件。`on_unload`、命令方法和 `on_message` 抛出异常会被记录，调度继续。`on_message` 的非法返回类型会被记录并跳过。当前 `dispatch_command` 对字符串以外的返回值直接透传，命令必须遵守返回类型约定，否则路由读取 `handled` 时可能失败。

## 插件发现与分发

### 本地目录

`Settings.plugins_dir` 默认为 `Path("plugins")`，可通过环境变量或 `.env` 中的 `PLUGINS_DIR` 指定。相对路径以服务工作目录为基准。`app/main.py` 在应用启动时先调用 `discover_directory(cfg.plugins_dir)`，再调用 `discover_entry_points()`，最后启动插件和各 Channel。

目录发现按名称排序扫描一层，跳过以 `_` 开头的文件和目录。支持独立 `.py` 文件，或使用 `__init__.py` 的子目录。没有 `__init__.py` 时尝试 `plugin.py`。每个模块按以下顺序发现插件。

1. 如果提供可调用的 `create_plugin()`，调用它，返回一个 `Plugin` 实例或可迭代的 `Plugin` 实例集合。
2. 否则尝试显式导出 `PLUGIN`、`PLUGINS`，两个名字都存在时依次处理。可导出实例、实例集合或产出其中一项的无参可调用对象。
3. 无显式导出时，查找模块内定义的非抽象 `Plugin` 子类，并无参实例化。

### 第三方 PyPI 包

`discover_entry_points()` 读取 `importlib.metadata.entry_points(group="agy_assistant.plugins")`。入口对象可为实例、实例集合，或可无参调用并返回上述结果的对象。无参 `Plugin` 子类可以直接用作入口对象。

以下是完整的最小 `pyproject.toml`。将[示例插件源码](../plugins/example_ping.py)复制到第三方项目根目录，与这个文件同级，模块文件名为 `example_ping.py`。

```toml
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "agy-assistant-example-ping"
version = "0.1.0"
description = "Example /ping plugin for agy-assistant"
requires-python = ">=3.11"
dependencies = ["agy-assistant>=0.2.0"]

[project.entry-points."agy_assistant.plugins"]
example_ping = "example_ping:ExamplePing"

[tool.setuptools]
py-modules = ["example_ping"]
```

在分发项目目录运行 `python -m pip wheel --no-deps .` 可构建 wheel。把 wheel 安装到宿主使用的 Python 环境，并确保该环境已安装兼容的 `agy-assistant`，重启服务后即可发现。使用上述示例验证入口点时，把 `PLUGINS_DIR` 指向空目录即可避开同名本地示例的注册冲突。

## `example_ping` 逐行导读与本地测试

按 [`plugins/example_ping.py`](../plugins/example_ping.py) 的源码顺序阅读。

1. `from __future__ import annotations` 让 `InboundMessage` 和 `PluginContext` 可以放在 `TYPE_CHECKING` 分支。`Plugin`、`PluginResult` 和 `plugin_command` 在运行时导入。
2. `ExamplePing(Plugin)` 用 `name` 提供唯一标识，声明 `version`、`description` 和 `priority`。这个模块依靠自动发现，无须导出工厂。
3. `on_load` 和 `on_unload` 记录生命周期事件。`on_message` 只在 DEBUG 级别记录渠道名并返回 `None`，普通消息照常进入原有路由。
4. `@plugin_command("ping", description=...)` 将异步 `ping` 方法注册为 `/ping`。方法内用两次 `perf_counter()` 之差计算本地准备回复的耗时，将 `pong`、`msg.channel` 和毫秒数写入 `reply_text`。这个数值只覆盖两次调用之间的工作，可能显示为 `0.000 ms`。`handled=True` 和 `stop_propagation=True` 在插件回复后结束本条命令的调度。

保持默认 `PLUGINS_DIR` 并重启服务。从已获授权的 Telegram 或 QQ 会话发送 `/ping`，即可收到形如 `pong (qq) · 0.001 ms` 的回复。下例用 `pytest` 异步测试直接验证被动钩子。仓库设置了 `asyncio_mode = "auto"`，异步测试无需额外标记。

```python
from pathlib import Path

from app.channels import ChannelRegistry, InboundMessage, make_session_key
from app.config import Settings
from app.plugins import PluginContext, PluginManager


async def test_message_passes_through() -> None:
    manager = PluginManager()
    discovered = manager.discover_directory(Path("plugins"))
    assert any(plugin.name == "example_ping" for plugin in discovered)
    ctx = PluginContext(settings=Settings(_env_file=None), channel_registry=ChannelRegistry())
    msg = InboundMessage(
        channel="qq",
        session_key=make_session_key("qq", "test-user", scope="c2c"),
        sender_id="test-user",
        chat_id="test-user",
        text="普通消息",
    )
    await manager.startup(ctx)
    try:
        assert await manager.dispatch_message(msg, ctx) is None
    finally:
        await manager.shutdown()
```

运行 `pytest -v tests/test_example_plugin.py tests/test_app_wiring.py` 可覆盖发现、装卸、命令、普通消息放行和实际路由接线。延迟断言应检查格式和单位，避免依赖机器速度。

Plugin 在宿主进程内运行，应只加载已审查且信任的代码，包含导入时会执行的代码。插件可以访问 `PluginContext.settings` 和宿主环境。禁止将密钥写入日志、回复、异常文本或外部请求。避免整包记录 `InboundMessage.raw` 或配置对象。

## 接入新 Channel

以下以拟接入的飞书和企业微信为例。参考 [QQ 适配器](../app/channels/qq/channel.py) 中的事件转换、白名单和出站投递，以及 [QQ 配置指南](qq-bot-setup.md)。

### 实现传输契约和能力降级

继承 `Channel`，提供 `name` 和 `capabilities`，实现以下异步方法。平台事件通过适配器认证、过滤后，构造成 `InboundMessage` 并调用 `await router.handle_message(msg)`。

| 方法 | 返回类型与职责 |
| --- | --- |
| `start(self)` / `stop(self)` | `None`，启动或关闭连接、后台任务和客户端 |
| `send_message(self, msg: OutboundMessage)` | `str \| None`，返回可用的发送消息 ID |
| `send_proactive(self, session_key: str, text: str)` | `bool`，返回整条主动消息的投递结果 |
| `edit_message(self, session_key: str, message_id: str, text: str, *, parse_mode: str \| None = None)` | `str \| None`，有编辑能力时返回更新后的消息 ID，基类默认返回 `None` |
| `send_typing(self, session_key: str)` | `None`，有能力时显示输入状态，基类为空操作 |

按平台实际权限填写 `ChannelCapabilities`。

| 字段 | 声明和降级 |
| --- | --- |
| `supports_stream_edit` | 关闭时 `AssistantRouter` 只发送最终回复 |
| `allows_plain_urls` | 关闭时共享路由和主动投递注册表调用 `sanitize_outbound_urls` 将 HTTP(S) 链接转为不可点击文本 |
| `supports_markdown` | 关闭时 `AssistantRouter.send_reply` 清空 `parse_mode`，适配器按纯文本发送 |
| `supports_proactive_push` | 关闭时 `ChannelRegistry` 跳过该主动投递目标，可进入已配置的回退 |
| `supports_typing_indicator` | 关闭时共享路由跳过 `send_typing` |
| `supports_media_attachments` | 声明附件能力。适配器负责映射 `MediaAttachment`，共享路由会将已有附件的文件名和可用的本地路径加入提示 |
| `max_message_len` | 共享回复按该值分段。主动投递和适配器直发也要遵守平台长度限制 |

### Session Key 与白名单

私聊用稳定的用户或会话标识，群聊用稳定的群标识。`chat_type` 取 `"private"` 或 `"group"`，渠道自己的 `scope` 可区分 `p2p` 和 `group`。例如飞书可以使用 `feishu:p2p:<open_id>` 和 `feishu:group:<chat_id>`，企业微信可按同一结构定义 `wecom` 命名空间。出站时解析并校验渠道、作用域、目标 ID 和授权范围。

```python
from app.channels import make_session_key, parse_session_key

private_key = make_session_key("feishu", "ou_example", scope="p2p")
group_key = make_session_key("feishu", "oc_example", scope="group")
assert parse_session_key(private_key) == ("feishu", "p2p", "ou_example")
assert parse_session_key(group_key) == ("feishu", "group", "oc_example")
```

白名单采用 fail-closed。空白名单、缺失标识或未命中时拒绝入站及主动投递。群聊默认关闭，显式启用后校验群白名单，并为平台定义群成员授权规则。QQ 单聊使用 `Settings.allowed_qq_users`，群聊受 `qq_allow_group_chat` 和 `allowed_qq_groups` 控制，用户白名单有值时再校验发送者。

### 密钥隔离和应用注册

1. 在 [`app/config.py`](../app/config.py) 用 `Field(default="", repr=False)` 定义新的密钥字段。现成例子是 `qq_bot_app_secret`，该配置隐藏字段的 `repr` 输出，仍需避免序列化或记录密钥。
2. 在 [`app/agy_runner.py`](../app/agy_runner.py) 检查 `build_sanitized_env` 的覆盖情况。它按不区分大小写的 `STRIPPED_SECRET_ENV_KEYS` 和 `_BOT_SECRET`、`_APP_SECRET` 后缀剥离子进程环境变量。将其他命名的敏感项显式加入集合，包括需要保护的应用标识，QQ 的两个环境变量都已显式列入。
3. 在 [`pre_tool_guard.py`](../workspace_template/.agents/hooks/pre_tool_guard.py) 的 `SENSITIVE_PATTERNS` 增加新密钥名和需要保护的文件路径。这是 `agy` 工具调用侧的第二道隔离，现有规则显式拦截 QQ 凭据名称及 `.env` 等路径。
4. 在 [`app/main.py`](../app/main.py) 的 `create_app` 中，根据凭据是否齐备构建新适配器，并调用 `channel_registry.register(channel)`，复用已经创建的 `router`。`ChannelRegistry.start_all()` 和 `stop_all()` 负责调用适配器生命周期。QQ 的实际接线如下，`cfg`、`router` 和 `channel_registry` 均为该函数的局部变量。

```python
qq_channel = QQChannel(settings=cfg, router=router) if cfg.qq_bot_configured else None
if qq_channel is not None:
    channel_registry.register(qq_channel)
```

应用默认将 Proactive Job 结果交给 `ChannelRegistry.send_proactive(session_key, text, fallback_session_key=...)`，使用任务绑定的 `target_session_key` 作为主目标。仅当非 Telegram 主目标投递失败时，才尝试配置中的首个有效 Telegram ID，成功时结束投递。返回值为 `(delivered, target_key)`。适配器应当在任一分段失败时报告 `False`。部分分段已送达时，回退仍会尝试发送完整结果。

### 上线测试清单

- 认证成功、认证失败、令牌过期刷新，确认错误日志没有凭据。
- 断线、重连与退避，重复事件去重，服务停止后释放资源。
- 缺少标识、空白名单、非白名单用户和群、默认关闭的群聊、合法私聊和已授权的群聊。
- 独立 Session Key、普通消息、插件命令、外链失活、Markdown/纯文本、流式编辑或最终回复、长消息分段和输入状态。
- `repr` 隐藏密钥，聊天及 Enrichment 子进程环境剥离密钥，`PreToolUse` 拦截密钥名和敏感文件。
- 主目标成功时只投递一次，失败或不支持主动推送时只尝试一个 Telegram 回退。覆盖未配置回退和回退自身失败的情况。
