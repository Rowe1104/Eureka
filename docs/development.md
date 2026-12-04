# S0 开发环境

## 启动与关闭

使用 Docker Engine 28 或更新版本和 Docker Compose v2。将仓库根目录的 `.env.example` 复制为 `.env`，保留开发专用凭据，按需修改 API 和 Web 的宿主端口。命令从仓库根目录执行。

```bash
docker compose -p eureka-dev config --quiet
docker compose -p eureka-dev up --build --detach --wait --wait-timeout 120
docker compose -p eureka-dev ps --all
```

默认 Web 为 `http://127.0.0.1:3000/`，API 进程健康检查为 `http://127.0.0.1:8000/healthz`。覆盖文件只在宿主回环发布这两个入口。PostgreSQL 16 和 SeaweedFS S3 在独立内部网络上运行。开发环境关闭 SeaweedFS 的遥测、WebDAV 和管理界面。API 与 Web 没有存储凭据，Worker 没有容器网络。真实模型调用和业务路由待后续开发。

SeaweedFS 是本地 S3 兼容实现。开发候选 MinIO 社区版上游已归档，SeaweedFS 按 Apache-2.0 许可提供可固定摘要的官方镜像。对象写入、读取、匿名拒绝和重建持久化由实际 S3 客户端检查；生产存储供应商和细分桶权限待相应 DEV 任务。

```bash
docker compose -p eureka-dev run --rm migrate alembic current --check-heads
docker compose -p eureka-dev down
```

`migrate` 在 PostgreSQL 接受连接后使用开发专用迁移身份执行 `alembic upgrade head`。启动 API 需要此命令成功完成。S0 的迁移历史为空，DEV-004 添加首个表结构。开发迁移身份使用数据库初始化角色，应用角色授权由 DEV-004 接入。

`down` 停止并移除该项目容器及网络，保留 PostgreSQL 和对象存储的命名卷。再次启动时使用同一项目名和配套环境。回退工程代码时先对对应项目执行 `down`，保留原卷及配置。

## 隔离验收

在有 Docker 和 Bash 的 Linux 或 WSL 环境，从根目录运行：

```bash
bash tools/check_compose.sh
```

脚本为验证单独创建 test 和 dev 两个 Compose 项目，使用各自示例凭据和命名卷。test 项目不发布端口，验证容器执行正式契约校验、Alembic 环境检查及真实存储测试。再以临时回环端口启动独立 dev 项目，验证 API、Web 与数据隔离，最后重建 test 项目容器并复核标记仍在。脚本停止测试项目并保留命名卷，GitHub-hosted runner 结束时回收隔离环境。

应用依赖由 `uv.lock` 和 `apps/web/package-lock.json` 锁定。容器基础镜像按版本和摘要锁定。开发镜像及软件安装需要访问各自公开包源和镜像仓库。
