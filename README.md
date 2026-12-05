# Data Analysis MCP Agent

![Framework: LangGraph | MCP](https://img.shields.io/badge/Framework-LangGraph%20%7C%20MCP-0078B5?style=flat)
![API: FastAPI SSE](https://img.shields.io/badge/API-FastAPI%20SSE-E05D44?style=flat)
![Sandbox: Docker](https://img.shields.io/badge/Sandbox-Docker-2496ED?style=flat)
![BIRD-SQL execution accuracy: 72.73% on 55 sampled questions](https://img.shields.io/badge/BIRD--SQL%20EX-72.73%25%20%2855%20samples%29-6B9E18?style=flat)

基于 **MCP（Model Context Protocol）**、**LangGraph** 与 **Docker 沙箱** 的自动化数据分析 Agent。支持只读 SQL 探索、容器级隔离 Python 统计/绘图、报错自动修复（Self-Correction）、人工审批中断恢复（Human-in-the-Loop）以及 BIRD-SQL 开源基准评测。

## 架构

```text
User Query -> FastAPI (SSE)
                │
                ▼
         [schema_linker] ──(MCP: list_tables / get_table_schema)
                │
                ▼
            [planner] ◀──────────────┐
                │                    │ (SQL/Python 报错且 retry <= max_retries)
                ▼                    │
        [human_approval] (可选 HITL)  │
                │                    │
                ▼                    │
         [tool_executor] ────────────┘
           ├── MCP: database-server (SQLite 只读 + 结果截断/落盘 CSV)
           └── MCP: sandbox-server  (Docker 断网/限核/只读根文件系统执行 Python)
```

## 快速开始

### 1. 安装依赖与配置环境变量

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
# 编辑 .env 填入 OPENAI_API_KEY / OPENAI_BASE_URL / LLM_MODEL
```

### 2. 构建 Docker 沙箱镜像（需先启动 Docker Desktop）

```powershell
docker build -t data-agent-sandbox:latest ./sandbox
```

### 3. 初始化示例电商数据库

```powershell
python scripts/init_sample_db.py
```

### 4. 启动 FastAPI 服务

```powershell
uvicorn api.server:app --host 127.0.0.1 --port 8000
```

### 5. 发送分析请求（SSE 流式）

```powershell
curl -N -X POST http://127.0.0.1:8000/analyze/stream `
  -H "Content-Type: application/json" `
  -d '{"query": "统计各商品品类的已完成订单总销售额，并画出柱状图保存为 category_sales.png"}'
```

生成的图表可通过 `http://127.0.0.1:8000/artifacts/category_sales.png` 访问。

## BIRD-SQL 评测

下载 BIRD-SQL `dev` 数据集后，运行消融实验（对比无自愈 `max-retries=0` 与开启自愈 `max-retries=3`）：

```powershell
python -m eval.eval_bird --dev-json /path/to/dev.json --db-root /path/to/dev_databases --limit 100 --max-retries 0
python -m eval.eval_bird --dev-json /path/to/dev.json --db-root /path/to/dev_databases --limit 100 --max-retries 3
```
