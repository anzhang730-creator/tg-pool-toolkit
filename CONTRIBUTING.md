# 贡献指南

## 开发环境

```bash
git clone <repo>
cd tg-pool-toolkit
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
python smoke.py
```

## 提交前自查

1. `python -m compileall -q .` 无报错
2. `python smoke.py` 输出 `SMOKE OK`
3. **不提交任何真实密钥**（`.env` 已在 `.gitignore` 中）
4. 不提交 `data/` 目录（含账号 session 等隐私数据）

## 代码规范

- Python 3.12+，使用类型注解
- 参数一律外置（环境变量 / CLI），不写死在代码里
- 网络请求必须有超时和重试
- 错误处理不掩盖功能缺失
- 注释解释「为什么」（协议细节、竞态、限速原因），不写「是什么」

## 新增接码平台

1. 在 `sms.py` 的 `SmsProvider` 下实现子类，接口固定：

```python
async def buy(self, country: str, product: str = "telegram") -> SmsOrder
async def wait_code(self, order_id: str, timeout: int = 180, interval: int = 5) -> str | None
async def finish(self, order_id: str) -> None
async def cancel(self, order_id: str) -> None
async def balance(self) -> float | None
```

2. 在 `get_provider()` 注册分支
3. 在 `smoke.py` 增加契约断言
4. 在 `config.py` 增加密钥字段与 `.env.example` 对应项

## 新增云服务/API 封装

请确保：

- 密钥从 `os.environ` 读取，有明确缺省值
- 提供 `.env.example` 条目
- 不硬编码真实域名、IP、账号

## Issue 提交

请包含：

- 操作系统与 Python 版本
- 复现步骤
- 完整报错堆栈
- 相关配置（**脱敏后的**）
