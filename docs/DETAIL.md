# dsh-wx 详细说明

## 为什么有这个插件

在这之前，「查微信」每次都要我现场回忆 python 路径、SQLCipher 参数、分片目录和 session.db 的表名，然后写一次性脚本。做法不稳定，出错也没法复现。

`dsh-wx` 把这些收成一个标准 host plugin：装进 profile 之后，`wx_status` / `wx_chats` / `wx_messages` / `wx_search` 就是我的常规工具，和其他插件一样调用。

## 结构

```
dsh-wx/
  index.js          插件入口：spawn sidecar、注册四个工具
  sidecar.py        常驻 py 子进程：JSON-lines 协议，复用 wxreader
  cordis.patch.yml  insert id=wx，config 带 python / readerRoot
  locale/{zh,en}.json
  icon.svg
```

`index.js` 只做两件事：把请求转给 sidecar，把结果渲染成文本。真正读库的是 `sidecar.py` 里的
`WeChatReader`（来自 `dsh-wechat-todo/bridge/wxreader`）。

## 读取层复用

不复用会踩的坑，已经踩过一遍：

- 密钥在 `~/.config/rion-wechat-reader/keys.json`，`path_keys[相对路径]` = 64 位 hex key + 32 位 hex salt
- 每页尾 80 字节是保留区，IV 取保留区前 16 字节，AES-256-CBC 无填充
- 表名 = `Msg_` + md5(会话 username)
- `message_content` 可能是 str 也可能是 bytes；zstd 压缩过要先解
- 企业微信互通消息在 `message/biz_message_0.db`，不在 `message_0~4.db`

`wxreader` 全部处理好了，本插件只调用它。

## 只读边界

- 打开数据库用只读模式，不执行任何 INSERT / UPDATE / DELETE
- 不读取 `keys.json` 的内容做任何留存或输出
- 不发消息、不点赞、不改备注

## 验收方式

```
python sidecar.py --selftest
```

应输出 `driver: ok`、`shards: 8`、`message_dbs: 8`，并给出 `session_chats` 与 `groups` 的真实条数。

装进 profile 后：

```
plugin_manager action=list_plugins   # 确认 wx / dsh-wx 出现在列表且 enabled
```

然后直接调 `wx_status`，看到的就是同一份 health。