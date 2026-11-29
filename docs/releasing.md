# 发版流程

本文说明 codelet 的版本号管理、Windows 桌面版的发版步骤，以及出问题时怎么处理。

## 一句话版本

```bash
python scripts/bump-version.py 0.1.10
git commit -am "chore(release): bump version to v0.1.10"
git tag v0.1.10
git push origin main v0.1.10      # 推送 tag 即触发构建与发布
```

推到 `main` 但**不打 tag**，只会跑 CI，不会发版。

---

## 两条流水线

| Workflow | 触发 | 做什么 |
| :--- | :--- | :--- |
| [ci.yml](../.github/workflows/ci.yml) | 推送到 `main`、PR、手动 | 版本号一致性检查 → `pytest` → JS 语法检查。约 2–3 分钟，同一分支有新提交时自动取消旧的运行 |
| [release-windows.yml](../.github/workflows/release-windows.yml) | 推送 `v*` tag、手动 | 校验 tag 与版本号 → `pytest` → PyInstaller 打后端 → electron-builder 打包 → 生成发布说明 → 创建 GitHub Release。约 5 分钟 |

两者都在 `windows-latest` 上运行（部分测试依赖 Windows 行为）。

## 版本号

版本号写在 6 个文件的 7 处，**不要手改**，统一用脚本：

| 文件 | 位置 |
| :--- | :--- |
| `pyproject.toml` | `[project] version` |
| `codelet/__init__.py` | `__version__` |
| `desktop/package.json` | 顶层 `version`（决定安装包文件名） |
| `desktop/package-lock.json` | 顶层 `version` 与 `packages[""].version` |
| `README.md` / `README_EN.md` | Version 徽章 |

```bash
python scripts/bump-version.py 0.2.0           # 改版本（可带 v 前缀，支持 0.2.0-rc.1）
python scripts/bump-version.py --check         # 检查 7 处是否一致
python scripts/bump-version.py --check v0.2.0  # 并检查是否与 tag 相符
```

脚本只替换版本号本身，其余格式逐字节保留。CI 每次推送都会跑 `--check`；发版流水线会跑 `--check <tag>`，tag 与文件里的版本不一致时直接失败，不会产出"Release 叫 v0.2.0、安装包却是 0.1.9"的错配。

版本规则：**每次发版默认只递增第三位**（`0.1.9 → 0.1.10 → 0.1.11`），不论这一版包含新功能还是修复——这一版具体改了什么由发布说明分组体现。只有在维护者明确决定进入新阶段时才递增第二位（如 `0.1.x → 0.2.0`）。

## 发版步骤

### 1. 发版前检查

- `main` 上最新一次 CI 是绿的：`gh run list --workflow CI --limit 1`
- 预览这次的发布说明（tag 还不存在时会统计到 `HEAD`）：

  ```bash
  python desktop/scripts/gen-release-notes.py --tag v0.1.10
  ```

  如果某条提交归类不对、措辞不好，在打 tag 前改掉（见下文"提交信息规范"）。

### 2. 改版本、提交、打 tag、推送

```bash
python scripts/bump-version.py 0.1.10
git commit -am "chore(release): bump version to v0.1.10"
git tag v0.1.10
git push origin main v0.1.10
```

`chore(release): bump version ...` 这条提交会被发布说明自动忽略，请保持这个格式。

### 3. 盯构建

```bash
gh run watch $(gh run list --workflow "Release Windows Desktop" --limit 1 --json databaseId --jq '.[0].databaseId') --exit-status
```

成功后 Release 页面会有 5 个文件：

| 文件 | 用途 |
| :--- | :--- |
| `codelet-Setup-x.y.z.exe` | 安装版（推荐），支持自动更新 |
| `codelet-Setup-x.y.z.exe.blockmap` | 自动更新的增量下载数据 |
| `codelet-x.y.z-portable.exe` | 单文件便携版，**不会自动更新** |
| `codelet-x.y.z-win-x64-unpacked.zip` | 解压即用的目录版 |
| `latest.yml` | `electron-updater` 读取的更新清单，指向最新的 Setup |

已安装的桌面版会通过最新 Release 里的 `latest.yml` 发现新版本。

### 4. 发版后

```bash
gh release view v0.1.10          # 检查说明和附件
```

装一次 Setup 版，确认能启动、设置 → 关于里版本号正确。

## 发布说明怎么生成

[gen-release-notes.py](../desktop/scripts/gen-release-notes.py) 取"上一个 `v*` tag → 本次 tag"之间的提交，按 [Conventional Commits](https://www.conventionalcommits.org/) 前缀分组，生成英文说明：

| 提交前缀 | 分组 |
| :--- | :--- |
| `feat` | ✨ New Features |
| `fix` | 🐛 Bug Fixes |
| `perf` `refactor` `style` `ui` `enhance` | ⚡ Improvements |
| `docs` `test` | 📝 Docs & Tests |
| 其他（`chore` `ci` `build` …） | 🔧 Maintenance |
| 不符合规范的提交 | ⚡ Improvements |
| `chore(release): bump version …` | 忽略 |

所以**提交信息就是发布说明**：

- 写成 `type(scope): 一句话说明`，例如 `fix(web): stop the spend tile from overflowing`；scope 会显示为粗体前缀。
- 首字母会自动大写，用英文写。
- 一个提交混了功能和修复时，按最主要的性质选类型。

## 手动触发

在 Actions 页面运行 **Release Windows Desktop**，或用 gh：

```bash
# 只构建、不发布：验证打包流程（产物在该次运行的 Artifacts 里，名为 codelet-desktop-windows）
gh workflow run "Release Windows Desktop" --ref main

# 重新构建并发布一个已存在的 tag（例如修了 workflow 之后补发）
gh workflow run "Release Windows Desktop" -f tag=v0.1.10
```

填了 tag 时，流水线会检出**那个 tag 对应的提交**来构建，不是 `main` 的最新代码。

## 出问题怎么办

| 现象 | 原因与处理 |
| :--- | :--- |
| `tag vX does not match file version(s) Y` | 忘了跑 `bump-version.py`，或者 tag 打在了改版本之前的提交上。删掉远端 tag（`git push origin :refs/tags/vX`）和本地 tag（`git tag -d vX`），在改好版本的提交上重新打 |
| `versions disagree: ...` | 有人手改了某个文件的版本号。跑 `python scripts/bump-version.py <版本>` 统一 |
| 测试失败 | 正常修复后推 `main`，然后删 tag 重打（见上一行），或直接发下一个补丁版本 |
| Release 已经发出，但内容有问题 | **优先发一个新的补丁版本**，不要复用旧 tag：已安装的客户端可能已经通过 `latest.yml` 拉到了旧包。确实要撤回时：`gh release delete vX --cleanup-tag --yes` |
| 想在不发版的情况下验证打包 | 用上面的"只构建、不发布"手动触发 |

## 已知限制

- **安装包未签名**（`CSC_IDENTITY_AUTO_DISCOVERY=false`），用户首次运行会看到 Windows SmartScreen 提示。签名需要购买代码签名证书。
- 只构建 Windows 版；macOS / Linux 用户从源码运行（见 [USAGE.md](../USAGE.md)）。
- 便携版不支持自动更新。
