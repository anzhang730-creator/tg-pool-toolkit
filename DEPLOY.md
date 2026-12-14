# 部署到 GitHub 说明

本压缩包是一份已经 `git init` 并完成提交的仓库，直接推送即可，无需重新初始化。

## 包内结构

```
tg-pool-toolkit/
├── .github/workflows/ci.yml    CI（语法检查 + 自检 + 密钥扫描）
├── .git/                       已初始化的 git 仓库（2 次提交）
├── .gitignore / .gitattributes
├── .env.example                配置模板
├── LICENSE                     MIT
├── README.md                   项目说明（含交流群与免责声明）
├── CONTRIBUTING.md             贡献指南
├── publish.ps1                 一键发布脚本
├── requirements.txt
├── data/
│   └── proxies.txt.example     代理清单示例
└── *.py                        27 个模块与工具脚本
```

**包内不含**：真实密钥、`.env`、数据库、session、代理清单真实内容、第三方二进制。

## 部署步骤

### 1. 解压

```bash
unzip tg-pool-toolkit.zip
cd tg-pool-toolkit
```

Windows：

```powershell
Expand-Archive tg-pool-toolkit.zip -DestinationPath .
cd tg-pool-toolkit
```

### 2. 验证完整性（可选但建议）

```bash
git log --oneline
# 应看到 2 条提交

python -m venv .venv
.venv/bin/pip install -r requirements.txt      # Linux/macOS
# .venv\Scripts\pip install -r requirements.txt  # Windows
cp .env.example .env
.venv/bin/python smoke.py
# 应输出 SMOKE OK (7 checks)
```

### 3. 推到 GitHub

**方式 A：gh CLI 自动建仓**

```bash
gh auth login
cd tg-pool-toolkit
gh repo create <用户名>/tg-pool-toolkit --public --source=. --remote=origin --push
```

**方式 B：手动建仓后推送**

1. 打开 https://github.com/new
2. 仓库名填 `tg-pool-toolkit`
3. 选 **Public**
4. **不要**勾选 README / .gitignore / license（会冲突）
5. 创建后执行：

```bash
cd tg-pool-toolkit
git remote add origin https://github.com/<用户名>/tg-pool-toolkit.git
git branch -M main
git push -u origin main
```

**方式 C：Windows 一键脚本**

```powershell
cd tg-pool-toolkit
.\publish.ps1 -Remote https://github.com/<用户名>/tg-pool-toolkit.git
```

### 4. 推送后

| 动作 | 位置 |
|---|---|
| 加 Topics | 仓库首页 About 齿轮 → `telegram` `automation` `proxy` `telethon` `sms` |
| 确认 CI 通过 | Actions 页 → check 与 secrets 两个 job 均应绿色 |
| 检查 README 渲染 | 首页确认架构图、表格、QQ 群链接正常 |

## 常见问题

**push 报 `remote origin already exists`**

```bash
git remote set-url origin https://github.com/<用户名>/tg-pool-toolkit.git
```

**push 报 `failed to push some refs`**

远程仓库建的时候勾了 README，先合并再推：

```bash
git pull origin main --allow-unrelated-histories
git push -u origin main
```

**CI 的 secrets job 失败**

说明扫描到疑似硬编码密钥。日志会给出文件与行号，改成 `os.environ.get(...)` 后重新提交。

**首次 push 要求认证**

```bash
git config --global credential.helper manager   # Windows
git config --global credential.helper store     # Linux（或用 SSH key）
```

## 迁移到自己的仓库后

`.git/config` 里没有远程地址（打包时已清除），需要按上面步骤添加。

如需改仓库名或转私有：GitHub 仓库 Settings → 顶部改名；Settings 底部 Danger Zone → Change visibility。

## 授权

MIT，见 LICENSE。二次开发、商用、私有部署均可。
