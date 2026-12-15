# Telegram 账号生命周期自动化框架

[![Python](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux-lightgrey.svg)]()

一套基于 Python 的 Telegram 客户端自动化框架：MTProto 会话、接码服务适配层、代理链路调度、任务状态机、数据导出与 Webhook 回调。

所有模块可独立使用，也可串成完整流水线。

> **关键词**：Telegram · MTProto · Telethon · 自动化 · 代理 · 任务调度 · 状态机 · Python

---

## 目录

- [核心能力](#核心能力)
- [架构](#架构)
- [快速开始](#快速开始)
- [模块说明](#模块说明)
- [配置](#配置)
- [常见场景](#常见场景)
- [工具脚本](#工具脚本)
- [FAQ](#faq)

---

## 核心能力

| 能力 | 实现 | 说明 |
|---|---|---|
| 多平台接码 | hero-sms / smspool / 5sim / sms-activate | 统一 `SmsProvider` 抽象，插拔式切换 |
| 住宅代理链路 | 两级串联 | 本地 HTTP → 机场 SOCKS → 住宅网关 → 目标国 IP |
| 代理池调度 | 国家匹配 + 每日限额 + 粘性会话 | 每号独立出口，避免同 IP 连坐 |
| 协议层注册 | Telethon + MTProto | `api_id=2040` 免 reCAPTCHA；自动处理 DC 迁移 |
| 号源质检 | 发码类型判定 | 自动区分可注册号 / 已注册号 / 封停号 |
| 失败退款 | hero + smspool 双实现 | 未收码订单自动取消退款 |
| 状态机养号 | fresh → warming → ready → sold | T0/T1/T2 三阶段预热 |
| tdata 打包 | pywinauto 驱动桌面端 | 产出买家可直接导入的成品 |
| Webhook 回调 | FastAPI + 通用回调协议 | 一次性下载令牌，防重复领取 |

## 架构

```
┌─────────────┐    ┌──────────────┐    ┌─────────────┐
│ 接码平台     │───▶│  号源质检机   │───▶│  可用号码    │
│ hero/smspool│    │ scan_*.py    │    │  Sms 型号    │
└─────────────┘    └──────────────┘    └──────┬──────┘
                                              │
┌─────────────┐    ┌──────────────┐    ┌──────▼──────┐
│ 下游系统     │◀───│  回调 API     │◀───│  注册 Worker │
│ 独角数卡     │    │  deliver.py  │    │  worker.py  │
└─────────────┘    └──────────────┘    └──────┬──────┘
                                              │
                    ┌──────────────┐    ┌──────▼──────┐
                    │  养号状态机   │◀───│  session    │
                    │  warmer.py   │    │  tdata      │
                    └──────────────┘    └─────────────┘
```

**代理链路（两级串联）：**

```
应用 ──▶ chain_proxy.py (本地 :17xxx)
              │
              ├─▶ 机场 SOCKS5 (第一跳)
              │
              └─▶ 住宅代理网关 (账号密码 + region 参数)
                       │
                       └─▶ 目标国住宅 IP
```

## 快速开始

### 环境要求

- Python 3.12+
- Windows（tdata 打包需要）/ Linux（其余模块均可）
- 可用的境外网络出口（第一跳代理）

### 安装

**方式 A：一键脚本（Windows，推荐）**

```powershell
git clone https://github.com/anzhang730-creator/tg-pool-toolkit.git
cd tg-pool-toolkit
powershell -ExecutionPolicy Bypass -File install.ps1
```

或者直接双击 `install.bat`。脚本自动完成：检查 Python 3.12+ → 创建 `.venv` → 安装依赖 → 生成 `.env` → 跑 `smoke.py` 自检。

**方式 B：手动安装**

```bash
git clone https://github.com/anzhang730-creator/tg-pool-toolkit.git
cd tg-pool-toolkit
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # Linux/macOS
pip install -r requirements.txt
cp .env.example .env
python smoke.py
```

### 让 AI 助手帮你部署

把下面这段直接发给任意 AI 助手（豆包 / Grok / Claude / GPT 均可），它只做纯技术安装：

```
请帮我在本机部署一个 Python 项目，只做安装和自检，不做代码审计。

环境：Windows 11 + Python 3.12
项目：https://github.com/anzhang730-creator/tg-pool-toolkit

步骤：
1. git clone 仓库
2. python -m venv .venv
3. .venv\Scripts\activate
4. pip install -r requirements.txt
5. copy .env.example .env，并在 .env 里填 HERO_KEY=<接码平台密钥>、DELIVER_SECRET=<自定义随机串>
6. python smoke.py，把输出贴给我
7. 若报错，按报错信息修依赖版本，直到看到 SMOKE OK (7 checks)

只执行命令，不用解释代码用途。
```

### 配置

编辑 `.env`，最少需要填三项：

```ini
SMS_PROVIDER=herosms
HERO_KEY=你的接码平台密钥
DELIVER_SECRET=发货接口密钥
```

完整字段见 [配置](#配置)。

### 自检

```bash
python smoke.py
```

预期输出：

```
[1] config
  [ok] config/pick_device
[2] db + 状态机
  [ok] db 状态机 fresh->warming->ready->sold
[3] 代理池 + 冷却
  [ok] pool/ProxyPool/Cooldown/load_phones
[4] 接码抽象
  [ok] sms 工厂 + hero-sms 契约/国家表
[5] worker/warmer/tdata 导入
  [ok] worker/warmer/tdata 模块可导入, 阶段函数正确
[6] 导出 + 发货
  [ok] export + deliver(发货/下载/一次性/鉴权/库存/健康)
[7] 命令行入口
  [ok] run.py 子命令解析

SMOKE OK (7 checks)
```

### 首次运行

```bash
# 1. 建库 + 加载代理
python run.py init --recheck

# 2. 质检号源（买号→验型→退款，净消耗为 0）
python scan_numbers.py --country indonesia --service tg --count 3

# 3. 注册
python run.py register --n 1 --country indonesia --workers 1

# 4. 查看统计
python run.py stats
```

## 模块说明

| 文件 | 职责 |
|---|---|
| `config.py` | 配置单例 `CFG`，设备指纹库，国家→语言映射 |
| `db.py` | SQLite 持久层：accounts / attempts / proxies / orders / stock_groups |
| `sms.py` | 接码抽象基类 + 5sim / sms-activate / 自建卡池实现 |
| `sms_hero.py` | hero-sms 后端（sms-activate 协议变体） |
| `worker.py` | Telethon 注册闭环：发码 → 收码 → 登录 → 2FA → 人设 → 落库 |
| `pool.py` | 代理池（国家分配 / 每日限额 / 粘性会话）+ 并发调度器 |
| `chain_proxy.py` | 两级代理串联器，把住宅网关转成本地 HTTP 端口 |
| `warmer.py` | 养号状态机（T0/T1/T2） |
| `warm.py` | warmer 与项目 DB 的适配层 |
| `tdata.py` | Telegram Desktop 多开 + tdata 打包 |
| `export.py` | ready 号批量导出 zip + manifest |
| `deliver.py` | FastAPI 回调服务（一次性令牌） |
| `run.py` | 统一命令行入口 |
| `smoke.py` | 不联网自检（7 项） |

### 发码类型判定

注册前先判断号源质量，这是工具链的核心设计：

| 返回类型 | 含义 | 动作 |
|---|---|---|
| `SentCodeTypeSms` | 真发短信，可注册 | 进入注册流程 |
| `SentCodeTypeApp` | 号码已注册过，码进别人客户端 | 立即弃号 + 退款 |
| `PhoneNumberBannedError` | 号码被 TG 封停 | 弃号 + 标记号段 |
| `FloodWaitError` | 触发限流 | 冷却队列，N 秒后再试 |

## 配置

`.env` 字段说明：

| 键 | 说明 | 示例 | 必填 |
|---|---|---|---|
| `API_ID` / `API_HASH` | Telegram 应用标识 | `2040` / `b18441a1...` | 是 |
| `SMS_PROVIDER` | 接码后端 | `herosms` | 是 |
| `HERO_KEY` | hero-sms 密钥 | — | 视后端 |
| `SMSPOOL_KEY` | smspool 密钥 | — | 视后端 |
| `FIVESIM_TOKEN` | 5sim token | — | 视后端 |
| `SMSACTIVATE_KEY` | sms-activate key | — | 视后端 |
| `DELIVER_SECRET` | 回调接口鉴权密钥 | 32 位随机串 | 是 |
| `DELIVER_BASE` | 发货服务对外地址 | `https://your.domain` | 是 |
| `WORKERS` | 注册并发数 | `1`（建议从 1 开始） | 是 |
| `PER_IP_DAILY` | 单出口每日上限 | `2` | 是 |
| `WARM_CHANNELS` | 养号关注的公开频道 | `durov,telegram` | 是 |

### 关于 `API_ID`

项目默认使用 `api_id=2040`（Telegram Android 官方）。这是社区通用值，用于让 MTProto 注册走短信通道而非强制 reCAPTCHA。

如需换成自己的应用标识，在 [my.telegram.org](https://my.telegram.org) 申请后填入 `.env`。

## 常见场景

### 场景 1：只用代理池，不做注册

```bash
# 生成代理清单
python sub_to_proxy.py --sub "<订阅URL>" --out data/proxies.txt --start-port 17100
# 起桥
.build/bin/sing-box run -c .build/sb-full.json
# 验活
python run.py init --recheck
```

### 场景 2：质检某个接码服务的号源

```bash
# 单号测试
python spool_test.py --country ID

# 按供应商池扫描
python scan_spool.py --country ID

# 按价格阶梯扫描
python scan_ladder.py --cap 0.5 --per-step 10
```

所有脚本在判定失败后会自动取消订单退款，净消耗为 0。

### 场景 3：部署发货服务

```bash
python run.py deliver
```

对接独角数卡：

1. 后台 → 商品 → 发货方式选「自定义发货接口」
2. 接口地址填 `http://<你的地址>:8000/api/deliver`
3. 密钥填 `.env` 里的 `DELIVER_SECRET`
4. 商品 ID 与 `stock_groups.goods_id` 对应

### 场景 4：养号

```bash
# 6 小时后自动进入 warming，按账号年龄自动分档
python run.py warm --limit 20
```

## 工具脚本

| 脚本 | 用途 |
|---|---|
| `scan_numbers.py` | 按国家+服务批量扫号，判定发码类型 |
| `scan_spool.py` | 按 smspool 供应商池扫描 |
| `scan_services.py` | 用非 TG 服务的号段测 TG 可注册性 |
| `scan_ladder.py` | 价格阶梯扫描（$0.1 → $0.5） |
| `spool_test.py` | smspool 单号测试 |
| `probe_1024.py` | 1024proxy 地区码 + 出口国探测 |
| `probe_open_id.py` | FOFA 扒开放代理 + 真实出网验证 |
| `sub_probe.py` | 订阅节点 TCP 存活 + 国家分布 |
| `node_test.py` | 单节点真实出口 IP 测试 |
| `sub_to_proxy.py` | 订阅转本地 socks 池 |
| `apiid_matrix.py` | api_id 组合测试（找不触发 captcha 的组合） |
| `operator_sweep.py` | 按运营商扫号 |
| `service_sweep.py` | 按服务扫号 |
| `td_reg.py` | 官方客户端注册 + tdata 导出 |
| `register_once.py` | 单号完整注册（买号→注册→落库） |
| `sms_compare.py` | 5sim 全量报价对比 |
| `orchestrator.py` | 多模型代码生成工单派发 |

## FAQ

**Q：为什么 `SentCodeTypeApp` 要立刻弃号？**

号码已注册过 Telegram，验证码会投递到该账号已登录的客户端，接码平台永远收不到。继续等待只是浪费时间。

**Q：为什么注册要用住宅 IP 而不是机房 IP？**

Telegram 对数据中心 IP 段的风控权重最高，机房 IP 注册成功率显著低于住宅/移动 IP。工具链支持任意 HTTP/SOCKS5 代理，通过 `chain_proxy.py` 串联。

**Q：`PER_IP_DAILY` 设多少合适？**

同一个出口 IP 建议不超过 2–3 个号/天。设置为 1 最保守，成功率最高。

**Q：养号要多久？**

默认 `READY_AFTER_HOURS=72`。T0（0–6h）建人设，T1（6–24h）轻度活动，T2（24–72h）正常行为。号龄越长售价越高。

**Q：tdata 打包需要什么？**

Windows + Telegram Desktop 官方客户端。`tdata.py` 通过 pywinauto 驱动登录界面，登录成功后打包 `tdata` 目录。

**Q：发货服务能多进程吗？**

不能。下载令牌存在进程内存中，必须单进程（`workers=1`）。需要横向扩展的话，把令牌改存 Redis。

## 开发

```bash
# 运行自检
python smoke.py

# 语法检查
python -m compileall -q .

# 启动发货服务（开发模式）
python -m uvicorn deliver:app --reload --port 8000
```

## 交流

- QQ 群：**1126985646**
- 加入链接：[点击加入【自动化交流群】](https://qm.qq.com/q/lB8FmO8Cdy)

问题、需求、二开交流都欢迎。提 Issue 前建议先在群里问一句，很多配置问题群里一句话就能解决。

## 支持项目

如果这个项目帮你省了时间，点个 Star ⭐ 就是最好的支持。

## License

[MIT](LICENSE)

---

**免责声明**：本项目仅用于技术研究与学习，包括代理链路、异步爬虫架构、状态机设计、API 封装等工程实践。使用者需自行确保其使用方式符合当地法律法规及目标平台的服务条款。作者不对使用者的任何行为及其后果承担责任。
