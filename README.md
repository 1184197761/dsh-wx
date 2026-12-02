# dsh-wx

Read-only WeChat query tools for [DeepSeek Harness](https://github.com/deepseek-ai). Installs into a DSH profile and exposes five tools: chat list, message history, full-shard keyword search, time-window scan, and an environment probe.

It does not send messages, does not write to any database, does not modify anyone's chat history, and does not read or copy key material. Everything is a `SELECT`.

## Tools

| Tool | Purpose |
| --- | --- |
| `wx_status` | Environment check: shard count, chat count, group count, reader root |
| `wx_chats` | List chats that have messages (1:1 / group / WeCom interop) with counts and `username` |
| `wx_messages` | Read one chat's messages, with paging and a date range |
| `wx_search` | Keyword search across every shard (including the `biz_message` WeCom interop DB), newest first |
| `wx_scan` | Pull new messages from all chats inside a time window, with noise filtering and a resumable cursor |

Typical flow: `wx_status` → `wx_chats(keyword)` to get a `username` → `wx_messages(chat)` or `wx_search(keyword)`.

## Requirements

- **Windows** with a locally logged-in WeChat 4.x install. The reader layer targets the SQLCipher databases WeChat writes under its data root.
- **Python 3.10+** with `sqlcipher3` and `zstandard` importable.
- **[dsh-wechat-todo](https://github.com/pythoner1984/dsh-wechat-todo)** installed on the same machine. This plugin does not reimplement database decryption; it reuses that project's `bridge/wxreader` package (SQLCipher read-only driver, shard discovery, zstd decompression, message rendering).
- No extra key configuration: `wxreader` reads `~/.config/rion-wechat-reader/config.json` and `keys.json`, read-only.

Self-check without the host:

```
python <plugin-dir>/sidecar.py --selftest
```

Or talk the protocol directly:

```
echo {"id":1,"cmd":"health"} | python <plugin-dir>/sidecar.py
```

## Install

```bash
dsh plugin install dsh-wx
```

Or from a checkout, add a `link:` dependency in the profile and list `dsh-wx` under `dsh.profile.bundles`. The bundled `cordis.patch.yml` inserts the plugin with a minimal config.

## Configuration

`cordis.patch.yml` → `config`:

| Key | Default | Meaning |
| --- | --- | --- |
| `python` | `python` | Interpreter name or absolute path |
| `readerRoot` | *(derived)* | Directory containing the `wxreader` package |
| `sidecar` | `sidecar.py` next to `index.js` | Override the sidecar path |
| `statusTool` / `chatsTool` / `messagesTool` / `searchTool` / `scanTool` | `true` | Set `false` to drop that tool |

`readerRoot` is deliberately not hard-coded. Resolution order:

1. the `readerRoot` config value,
2. `WX_READER_ROOT` in the environment,
3. `<DSH_HOME>/dsh-plugins/dsh-wechat-todo/bridge`,
4. `<DSH_HOME>/profiles/<DSH_PROFILE>/node_modules/dsh-wechat-todo/bridge`.

`DSH_HOME` defaults to `~/.dsh` and `DSH_PROFILE` to `desktop`. Set `readerRoot` explicitly only when `dsh-wechat-todo` lives somewhere unusual.

## Protocol

`sidecar.py` is a long-lived child process; stdin/stdout carry one JSON object per line. The host starts it once and reuses it, so the SQLCipher databases stay open (opening them costs a few hundred milliseconds).

```
{"id":1,"cmd":"search","args":{"keyword":"domain","limit":20}}
{"id":1,"ok":true,"data":{"keyword":"domain","total":14,"scanSec":1.23,"hits":[...]}}
```

Commands: `health`, `chats`, `messages`, `search`, `scan`.

## Known boundaries

- **Read-only by construction, and by intent.** There is no send path, no write path, no key handling. If you need to send, this is the wrong plugin.
- **A full-shard search still scans.** `wx_search` opens every shard; on a large account it takes 1-3 seconds. `wx_scan` is the cheaper path when you only want "what is new since X" — it carries a cursor so the next call resumes instead of rescanning.
- **One machine.** It reads the local WeChat data root, so it only sees what that machine's WeChat has synced.
- **Depends on `dsh-wechat-todo`.** Deliberately: reimplementing SQLCipher key extraction and zstd shard decoding in a second project would be duplicated maintenance with more places to leak a key.
- **No tests that run without a real WeChat install.** The reader layer needs real encrypted shards; `--selftest` checks the wiring, not the schema.

## License

MIT. See [LICENSE](./LICENSE).
