---
name: online-compiler-server
description: 用 OnlineCompilerEnyone/online-compiler-server 的 GitHub Actions 在云端编译 cmake 或 rust 工程，并把产物取回本地。适用于本机没装编译器、需要 Linux/Windows 双平台产物、或只想确认代码能否编过的场景。项目类型不在这两类内时不要使用。
---

# 在线编译（cmake / rust）

把工程交给 GitHub 的 runner 去编译，产物以 Actions Artifact 返回。工作流只调用 `cmake` 和 `cargo` 两条固定命令，**不会执行源码包里的任何脚本**。

## 能力边界

| 项 | 说明 |
| --- | --- |
| 项目类型 | `cmake`（根目录有 `CMakeLists.txt`）、`rust`（根目录有 `Cargo.toml`）；不支持 Node/Python/Go 等 |
| 目标平台 | `ubuntu-24.04`、`windows-2025` |
| 源码包 | zip / tar.gz / tar.xz，≤ 100 MiB |
| 产物 | Actions Artifact，保留 7 天，下载需要 token |
| 不可用 | litterbox 等免登录直链：catbox 系会拒绝 GitHub runner 的出口 IP（`Invalid uploader`），不要再尝试 |

## 前置条件

有对 `OnlineCompilerEnyone/online-compiler-server` 有 `Actions: Read and write` 权限的 token。脚本按此顺序取：

1. `--token` 参数
2. 环境变量 `GH_TOKEN` / `GITHUB_TOKEN`
3. 技能目录下的 `github_action_token.env`（一行 `GH_TOKEN=...`，不要提交到仓库）

## 最快用法

```bash
# 在工程目录旁边执行；默认 Ubuntu，产物解压到 ./dist
python <skill>/scripts/ocs.py build ./my-project

# 两个平台都要
python <skill>/scripts/ocs.py build ./my-project --os both --out dist

# 已经有源码包直链（CI 产物、对象存储、codeload 等）
python <skill>/scripts/ocs.py url https://example.com/proj.zip --type rust
```

脚本做的事：打包 → 推到临时分支 `ci-src-<id>` → 用 raw 直链触发工作流 → 轮询到结束 → 下载 Artifact 解压 → 删除临时分支。

## 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--os` | `ubuntu` | `ubuntu` / `windows` / `both` |
| `--type` | `auto` | `auto` 按 CMakeLists.txt / Cargo.toml 判定；判定失败会直接报错 |
| `--out` | `dist` | 产物解压目录，多平台时为 `dist/ubuntu`、`dist/windows` |
| `--request-id` | 时间戳 | 用于配对运行记录，需字母数字和 `-._` |
| `--build-args` | 空 | cmake 加到配置阶段（如 `-DCMAKE_TOOLCHAIN_FILE=...`）；rust 加到 `cargo build`（如 `--features foo`） |
| `--out-dir` | 空 | 指定产物目录（相对工程根），留空自动取 `build` / `target/release` |
| `--keep-branch` | 关 | 保留临时分支，便于复查源码包 |

## 产物结构

```
dist/ubuntu/
├── bin/
│   ├── hello            # Linux 可执行文件（无扩展名）
│   └── out/hello        # 若工程自定义了输出目录，层级保留
├── build.log
└── BUILD-INFO.txt       # request_id / project_type / runner / run 链接 / 构建时间
```

cmake 只收集可执行文件与库（`*.so*` / `*.a` / `*.exe` / `*.dll` / `*.lib` / 可执行位文件），排除 `CMakeFiles` 与对象文件；rust 只取 `target/release` 顶层文件（含 `.pdb`）。若一个都没匹配到，会回退为打包整个构建目录并在日志里告警。

## 手动触发（不依赖脚本）

```bash
TOKEN=...  # 有 Actions 权限
REPO=OnlineCompilerEnyone/online-compiler-server
curl -sS -X POST \
  -H "Authorization: Bearer $TOKEN" -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/$REPO/actions/workflows/compile-ubuntu.yml/dispatches" \
  -d '{"ref":"main","inputs":{"src_url":"https://.../proj.zip","project_type":"auto","request_id":"req-1"}}'
```

输入项：`src_url`（必填）、`project_type`（auto/cmake/rust）、`request_id`、`src_name`、`build_args`、`out_dir`。工作流名：`compile-ubuntu.yml`、`compile-windows.yml`。

## 排错

| 现象 | 处理 |
| --- | --- |
| `无法判定项目类型` | 确认 `CMakeLists.txt` / `Cargo.toml` 在压缩包根，或显式 `--type`；目前只支持这两类 |
| `源码包超过 100 MiB` | 先清理 `target/`、`build/`、`.git/` 再打包（脚本已自动排除这些目录） |
| 下载 Artifact 401 | token 缺 `Actions: Read` 权限；跨域重定向要剥掉 `Authorization`，脚本已处理 |
| `cmake 构建失败` | 看运行页 summary 里的日志尾部，或 `gh run view <id> -R <repo> --log-failed` |
| `cargo` 找不到依赖 | runner 无内网源，`Cargo.toml` 只能引用 crates.io 的公开依赖 |
| Windows 产物缺 DLL | MSVC 运行时库需静态链接或随包附带，工作流不会收集系统 DLL |

## 维护注意

- 修改工作流时不要引入"执行上传包内脚本"的步骤——这是刻意的安全边界。
- 新增项目类型时，同时更新：`project_type` 的 choices、构建步骤、产物收集分支、本文件的「能力边界」。
- 临时分支以 `ci-src-` 开头，异常中断可批量清理：`git push origin --delete ci-src-xxx`。
