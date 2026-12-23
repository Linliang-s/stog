# stog

[![MIT + NO CLAUDE (MITNC-1.0)](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)

在本机用 Git 分支和 Worktree 开发，在原来的 SVN 工作副本里审核、提交。适合有现成 SVN 工作副本，想用 Git 工具或并行开发多个任务的团队成员。

- SVN 工作副本继续归 SVN 管理。stog 在旁边新建一个独立 Git 仓库，不在 SVN 目录内创建 .git。
- Git 的 main 是本地快照，任务在各自的分支开发。无需 git-svn、远程 Git 服务或服务器端改造。
- 只导入选中的当前文件，不导入 SVN 历史。每次同步内容变化时产生一个新的快照提交。
- pull 和 auto 默认调用 svn update。apply 默认预览，带 --yes 后才回写。auto 只有显式指定 --branch 才自动回写。stog 没有提交 SVN 的命令。

## 运行

需要 Python 3.9+、Git 2.30+、SVN 命令行客户端 1.14+。运行时只使用 Python 标准库。已在 macOS 验证。

从源码目录可直接运行，以下方式只对当前终端会话生效。

    ./stog --help
    export PATH="$PWD:$PATH"
    stog --version

也可以在源码目录执行以下命令安装到用户工具环境。

    uv tool install --editable .

## 快速开始

假设已有工作副本 ~/work/app。第一次先检查文件清单，尤其是环境配置、证书、业务数据等。默认模板只是常见文件名过滤，无法识别所有敏感内容。即使没有远程仓库，快照内容仍会保留在本地 Git 历史中。

    cd ~/work
    stog config --default > app.rules.json
    # 也可以先输出内置模板：stog config --template spring-boot
    # 根据实际项目编辑 app.rules.json，保存在工作副本之外
    stog init app --config app.rules.json --dry-run --list
    stog init app --config app.rules.json
    # 或直接使用模板：stog init app --template spring-boot
    cd app-git
    stog status

默认创建同级 app-git。也可以用 stog init app ~/mirrors/app 指定一个尚不存在的新目录。初始化成功后会在 ~/.config/stog/mirrors.json 记下工作副本和镜像的对应关系。从 Git 镜像、它的任意工作树、SVN 根目录或 SVN 子目录都可以运行 stog。找不到记录时仍可用 stog -C ~/mirrors/app status。

### 每个任务一个工作树

    cd ~/work/app-git
    stog pull
    stog worktree add ../app-login -b feature/login
    stog worktree add ../app-export -b fix/export
    cd ../app-login
    stog hydrate --dry-run
    stog hydrate

也可以继续手动执行 git worktree add。stog worktree add 会从 main 创建工作树，并默认 hydrate。

将 app-login 和 app-export 分别交给 IDE 或 AI 工具。hydrate 是可选操作，只复制 local 配置中列出的文件。各工作树共享 Git 提交和分支，不共享未提交的修改。保持镜像主目录的 main 干净。可以让支持原生 Worktree 的工具直接在镜像上创建工作树。

### 审核一个任务

在任务工作树内按日常习惯提交需要回写的文件。首次使用 Git 时需要先配置自己的 Git 作者名与邮箱。

    cd ~/work/app-login
    git status
    git add -- src/login.java
    git commit -m "修复登录校验"
    stog diff
    stog apply
    stog apply --yes

也可以在主仓库选定一个分支，或用确定的提交 ID 固定待审核的版本。

    cd ~/work/app-git
    stog diff feature/login --stat
    tip=$(git rev-parse feature/login)
    stog diff "$tip"
    stog apply "$tip" --yes

只读取已提交的改动。A 和 D 自动安排 svn add 和 svn delete，M 修改工作副本文件。已识别的重命名按删除加新增处理，不保留 SVN 移动历史。检查列为跳过的路径，保护规则也会跳过业务修改。新增文件可能受 SVN 自动属性规则影响。

    cd ~/work/app
    svn status
    svn diff

在 IDE 中只勾选本次任务需要提交的路径，保留个人配置。确认新增和删除无误后手动提交，再刷新基线。

    cd ~/work/app-git
    stog pull --local

如果已经在 IDE 更新过工作副本，用 pull --local 即可。普通 pull 会先预检，再运行 svn update --ignore-externals --accept postpone。若遇到 SVN 冲突，工作副本可能已部分更新，Git 基线保持原样。先在 SVN 中解决冲突，再重新同步。

建议一项任务对应一个分支。任务提交 SVN 后，从新的 main 创建下一项任务。pull 不会移动已有工作树或自动变基。旧分支需要同事的新代码时，在该工作树中自行 git rebase main 并处理冲突。

## 自动同步（v0.2）

在已经初始化的 Git 镜像或任意关联工作树中执行。默认不启动后台进程。macOS 和 Linux 上每个镜像同一时间只运行一个自动同步任务。

### 定时拉取

    stog auto start
    stog auto status
    stog auto stop

启动后立即执行第一轮，此后每轮结束等待 60 秒。先检查本地状态，再非交互地运行 svn update，最后刷新 Git main。不会切换、合并或变基其他工作树。首次连接需要登录时，请先在 SVN 客户端完成认证。只在 IDE 内更新 SVN 的项目可以加 --local，跳过网络更新。

    stog auto start --local --interval 30

### 监听一个任务分支并回写

如已有后台任务，先执行 stog auto stop。以下示例监听已存在的本地 feature/login 分支。

    stog diff feature/login
    stog auto start --branch feature/login --interval 60
    stog auto status

**启动即授权 stog 将这个分支的 Git 提交写入原 SVN 工作副本，包括首次监听时分支上已有的改动。** 未提交的 Git 编辑不会回写。默认拉取仍会执行，想跳过网络更新可同时加 --local。只监听一个明确命名的本地任务分支，不能指定 main。

1. 第一轮对比任务分支与 main 的共同祖先，之后只处理上次成功处理的提交之后的增量。每次回写前仍检查保护规则、路径和三方合并冲突。
2. 修改直接写入工作副本，新增和删除会安排 svn add、svn delete。此时打开 IDEA 或使用 svn status、svn diff 审核。**不会自动执行 svn commit。**
3. 有待审的 SVN 业务改动时，后续同步暂停并定期重试。提交或撤销后自动恢复。已撤销的批次不会因轮询或进程重启再次写入。需要重新应用时可以停止自动任务，使用手动 diff 和 apply 审核。手动 apply 仍以分支共同祖先为准。
4. main 有未保存改动、SVN 有冲突、网络不可用或任务分支消失时，查看 stog auto status。处理问题后自动重试。若任务历史已重写或合入了其他基线，停止监听，审核代码并从最新 main 新建任务分支，避免回放旧改动。

### 调试与关闭

    stog auto once --local
    stog auto run --interval 30

once 立即执行一轮，run 在前台持续运行。两者和 start 接受相同的 --branch 和 --local 选项。once 也会实际同步。预览回写请用 stog diff。前台按 Ctrl+C 或在另一终端执行 stog auto stop，等待当前操作结束后退出。若 SVN 响应慢，停止请求可能需要稍后生效。停止不会撤销已完成的更新或回写。

后台任务可以在终端关闭后继续运行。每轮结果会追加到 .git/stog/auto.log。运行状态和最近一轮摘要写在 .git/stog/auto.json，各分支处理进度保存在 .git/stog/auto-cursors.json。保留这些本地元数据，任务分支建议使用唯一名称。未变化的文件会复用进程内的文件状态缓存。调整过滤规则前先停掉后台任务，核对配置后再启动。不要同时在另一个客户端执行 SVN 更新。

重启电脑后需要重新启动自动同步。可以先写入启动配置，确认后再加载：

    stog auto install --local --interval 60
    stog auto install --local --interval 60 --load
    stog auto uninstall

install 默认只生成 macOS LaunchAgent 或 Linux systemd 用户服务文件，不会立刻启动。

## Spring Boot 配置示例

假设工作副本是 ../app，可以先检查内置模板或 [Spring Boot 示例配置](examples/spring-boot.json) 筛选出的文件。可用模板：spring-boot、maven、gradle、node、python。

    stog config --template spring-boot
    ./stog init ../app --template spring-boot --dry-run --list
    ./stog init ../app --config examples/spring-boot.json --dry-run --list

示例排除编译产物、日志和环境配置，并将未纳管的 AGENTS.md 作为只读上下文。默认从 SVN 工作副本复制 application-local.properties 的操作只会在运行 stog hydrate 时发生。如果你的项目没有这个文件，请修改配置中的 local 数组或设为空数组。

启动多个服务实例前，请分别配置端口、文件存储路径、数据库、缓存和定时任务。hydrate 逐字节复制现有配置，不会替换绝对路径或隔离外部服务。

## 配置

配置只在初始化时从模板复制，保存在 Git 公共目录 .git/stog/config.json。执行 stog config 查看生效值，stog config --path 查看文件位置。修改后运行 stog pull --local 刷新快照与忽略项。修改排除规则不会清除已有 Git 历史。

| 字段 | 行为 |
| --- | --- |
| exclude | 忽略匹配文件，不导入、不回写。显式传入数组会替换这个字段的默认值。 |
| include | 额外导入匹配的 SVN 未纳管文件作为本地只读上下文。匹配范围内新建的 Git 文件也跳过回写。 |
| protect | 纳管文件可带着本地修改导入 Git，回写时跳过。内容会进入 Git 历史。 |
| protect_changelists | 按 SVN 变更列表名保护，默认包含 out。 |
| local | 指定具体的本地文件路径，排除出快照并加入 Git 忽略项。hydrate 复制到当前工作树，已有文件不覆盖。 |

路径相对 SVN 根目录，使用正斜线，不以斜线开头。以斜线结尾的目录如 src/test/ 匹配该目录下所有文件。没有斜线的模式如 *.log 匹配各级文件名。其余模式按 Python fnmatchcase 匹配相对路径，星号可以跨目录。local 仅接受文件路径。排除优先于导入。Git 自己的忽略规则和 stog 过滤规则是两套机制，请检查 git status。不要强制添加本地配置。

默认导入纳管文件，拒绝把普通未提交改动作为新的基线。若文件仅供本机使用，可放入受保护的 SVN 变更列表或配置 local。需要共享的业务修改请先单独审核并提交。不要把含密钥的配置仅标记为 protect。

## 冲突、恢复与边界

- 回写取任务提交与受管基线的共同祖先，按路径比较基线、当前 SVN 文件和任务内容。双方修改同一文本文件时调用 git merge-file 做三方合并。已有本地修改可能与任务改动合并到同一文件，提交前需要逐个检查。
- 在写入前检查整批改动。重叠修改、二进制双方修改、删除本地已改文件、未纳管文件重名等冲突会阻止整批写入。先在原工作副本处理分歧并同步，再在任务分支解决冲突。无强制覆盖模式。
- 当前规则和任务基线记录的只读路径均生效。移出 out 不会自动解除旧基线的保护。若需要修改受保护文件，单独人工处理。
- 每个镜像通过 .git/stog/lock 串行执行写入。锁文件记录 PID；若该进程已退出，下一次写入会自动清理残留锁。执行时请停止其他进程对同一工作副本的写操作。执行失败会尝试反向撤销本次写入，保留原有改动。文件系统与 SVN 不提供跨文件原子事务，断电或强制终止后请先运行 stog doctor，并核对 svn status 和 svn diff。
- 不同步空目录、SVN 属性、锁、分支或标签。请使用完整独立工作副本。暂不支持 externals、切换路径、符号链接、Git 子模块和仅修改可执行权限。文件内容比较按工作副本实际字节进行。大型二进制变更会占用相应内存。
- 不要将镜像推送到未经批准的远程服务。镜像中的本地路径、保护信息和配置位于 .git/stog，普通 git clone 不会复制它们。需要换位置或换 SVN 分支时建议重新建镜像，保留旧仓库直至任务处理完毕。

初始化预览会提示疑似密钥或凭据文件，但不会代替人工检查。初始化或日常使用中可用 `stog doctor` 检查工具版本、镜像、工作副本、锁和自动同步状态。

## 验证

    python3 -m unittest discover -s tests -v

测试需要 svnadmin。测试创建临时 file:// SVN 仓库和 Git 工作树，覆盖真实更新、并发修改、回写、保护、冲突及回滚，不需要公司服务器。

## 许可证

stog 采用 [MIT + NO CLAUDE（MITNC-1.0）](LICENSE) 源码可用许可证。第 2 条将 Anthropic 及条款中列明的相关方排除在授权范围之外。复制或分发时，请保留版权声明、许可声明和第 2 条的完整内容。

本许可适用于 stog 本身，不会改变用 stog 同步的项目原有的许可条款。
