# Job Copilot

Job Copilot 是可自托管的求职辅助应用，结合流式对话、文档检索、结构化面试练习和简历工作流。前端使用 Vue 和 Pinia，后端使用 Python。 [English](README.md)

[小型服务器配置与离线压测](deploy/V3-small-host.md)

## 架构

```mermaid
flowchart LR
  UI[Vue 与 Pinia] -->|HTTP JSON 与 SSE| API[FastAPI]
  API --> DB[(MySQL 业务数据)]
  API --> Chat[会话服务]
  Chat --> Provider[配置的模型服务]
  Chat --> Tools[已注册工具]
  Chat --> Retrieval[文档检索]
  Retrieval --> Index[(FAISS 与 BM25)]
  API --> Files[(本地资源与生成文件)]
```

## 功能

- 在工作台进行需求澄清训练和业务代码推演，从对话中下载训练产物。升级时请保留可写的 `backend/data/` 目录，也可通过 `RCC_DATA_ROOT` 和 `ICT_DATA_ROOT` 指定持久化目录。
- 通过 SSE 逐段显示回答，可以接收生成文件事件以及回答完成后的引用校验。
- 执行已注册工具，设置单请求模型调用、工具调用和累计 Token 上限，支持在检查点应用追加指令，符合条件的调用路径有超时限制。
- 支持会话上传与已配置知识源的检索、候选去重和重排。离线工具可用于检索与回答质量评估。
- 持久化会话及工具执行状态，并提供面试练习、简历处理与文件下载。

## 账号与访客

访问 `/login` 注册或登录。当前浏览器的访客会话和用量会随登录转入账号。退出仅撤销当前设备的会话。管理员保留全站访问权限。生产环境需启用 HTTPS，通过可信代理转发带端口的原始 Host 和协议。参见[小型服务器限制](deploy/V3-small-host.md)。

## 本地启动

准备 Python 3.12、Node.js 22 和本地 MySQL 8。以下 Compose 仅在回环监听，使用临时存储和开发专用账号。

```sh
docker compose -p jc-dev-mysql -f deploy/docker-compose.dev.yml up -d --wait
cp .env.example .env
```

在根目录的 `.env` 中启用并设置 `MYSQL_HOST=127.0.0.1`、`MYSQL_PORT=3307`、`MYSQL_USER=jc_test`、`MYSQL_DATABASE=job_copilot_test`，密码使用上述开发 Compose 的临时配置。模型功能需配置 `DASHSCOPE_API_KEY` 或对应的提供商变量。配置凭据后，启动时可能调用提供商进行检查。请使用开发账号和合成文档。

```sh
cd backend
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
python scripts/init_db.py
python -m uvicorn app.main:app --host 127.0.0.1 --port 8018
```

Windows PowerShell 用 `Copy-Item .env.example .env` 复制模板，用 `.venv\Scripts\Activate.ps1` 激活环境。另开终端，在仓库根目录执行以下命令。

```sh
cd frontend
npm ci
npm run dev
```

访问 `http://localhost:5174`。前端代理到后端 8018 端口，健康检查路径为 `/api/v1/system/health`。

## 配置与测试

- 提供商与模型变量见 [环境模板](.env.example)。部署前生成独立的 `AUTH_SECRET` 并使用专用数据库账号。运行中的配置、上传文件、日志和索引保存在本地。
- 在 `backend/` 中运行 `ruff check .`、`python scripts/gen_env_example.py --check`、`python -m pytest tests -q -m "not mysql"`。MySQL 集成测试使用隔离的回环库，`TEST_MYSQL_PORT` 应与端口一致。
- 在 `backend/` 中运行 `python ../scripts/check_readme_facts.py --check`，在 `frontend/` 中运行 `npm run build`。CI 也覆盖 MySQL 集成。 [CI 配置](.github/workflows/ci.yml)
- 部署示例见 `deploy/`。实际部署前核对服务地址、凭据和运行资源目录。本地启动说明适用于开发环境。

## 已知边界与维护方向

模型可用性、延迟和结果质量依赖所选提供商及语料。检索指标适用于对应数据和实验配置，生产性能与回答正确率需要独立验证。使用可信输入在本地生成索引，公开演示使用合成简历和样例数据。后续维护重点是可重复演示、依赖更新与可公开的评测协议。

## 许可与致谢

Job Copilot v0.1.0 采用 [MIT 许可证](LICENSE)，并保留[第三方许可声明](THIRD_PARTY_NOTICES.md)。维护者为 EthanKai。

## 离线合成索引验证

在 `backend/` 运行 `python scripts/smoke_synthetic_index.py`，可用本地词项向量及临时目录验证真实 FAISS 构建、重载和检索。日常使用请通过应用配置的嵌入服务从源文档和知识条目重建索引。旧的无签名索引须重建，服务资源目录和索引签名密钥须保持私有。
