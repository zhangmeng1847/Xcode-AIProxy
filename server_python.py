"""
Xcode AI Proxy - Python 版本
使用 FastAPI 的 AI 代理服务，支持阿里云百炼多模型
模型：qwen3.5-plus、MiniMax-M2.5、glm-5、deepseek-v3.2（共用 DASHSCOPE_API_KEY）
"""

import os
import sys
import asyncio
import logging
from datetime import datetime
from typing import Dict, Any, Optional, Union
import json

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel
from dotenv import load_dotenv
import uvicorn

# 加载环境变量
load_dotenv()

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)

# 服务器配置
PORT = int(os.getenv('PORT', 3000))
HOST = os.getenv('HOST', '0.0.0.0')

# 重试配置
MAX_RETRIES = int(os.getenv('MAX_RETRIES', 3))
RETRY_DELAY = int(os.getenv('RETRY_DELAY', 1000)) / 1000
REQUEST_TIMEOUT = int(os.getenv('REQUEST_TIMEOUT', 60000)) / 1000

# 检查必需的环境变量
REQUIRED_ENV_VARS = {
    'DASHSCOPE_API_KEY': '阿里云百炼多模型 (qwen3.5-plus, MiniMax-M2.5, glm-5, deepseek-v3.2)'
}

for env_var, model_name in REQUIRED_ENV_VARS.items():
    if not os.getenv(env_var):
        logger.warning(f"⚠️ 缺少环境变量 {env_var} (用于 {model_name})，该模型将不可用")

# API 配置
API_CONFIGS = {}

# 阿里云百炼多模型支持（使用同一个 DASHSCOPE_API_KEY）
DASHSCOPE_API_KEY = os.getenv('DASHSCOPE_API_KEY')
if DASHSCOPE_API_KEY:
    # 模型映射：外部请求模型名 -> 实际发送给 API 的模型名
    DASHSCOPE_MODEL_MAP = {
        'qwen3.5-plus': 'qwen3.5-plus',           # 阿里云通义千问 Plus
        'MiniMax-M2.5': 'MiniMax-M2.5',         # MiniMax 模型
        'glm-5': 'glm-5',                  # 智谱 GLM（通过百炼）
        'deepseek-v3.2': 'deepseek-v3.2',         # DeepSeek V3
    }   

    for external_model, actual_model in DASHSCOPE_MODEL_MAP.items():
        API_CONFIGS[external_model] = {
            'api_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
            'api_key': DASHSCOPE_API_KEY,
            'type': 'dashscope',
            'name': f'阿里云百炼 {external_model}',
            'actual_model': actual_model,  # 实际发送给 API 的模型名
        }

if not API_CONFIGS:
    logger.error("❌ 未配置任何模型API密钥")
    sys.exit(1)

logger.info('📋 已加载模型配置:')
for model_id, config in API_CONFIGS.items():
    logger.info(f"   ✅ {model_id} ({config['name']})")

# FastAPI
app = FastAPI(title="Xcode AI Proxy", version="1.0.1")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class ChatCompletionRequest(BaseModel):
    model: str
    messages: list
    stream: bool = False
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    top_p: Optional[float] = None

async def with_retry(operation, max_retries=MAX_RETRIES, base_delay=RETRY_DELAY):
    last_error = None
    for attempt in range(1, max_retries + 1):
        try:
            logger.info(f"🔄 第{attempt}次尝试")
            return await operation()
        except Exception as error:
            last_error = error
            logger.error(f"❌ 第{attempt}次尝试失败: {str(error)}")
            if attempt < max_retries:
                delay = base_delay * attempt
                logger.info(f"⏳ {delay}秒后重试...")
                await asyncio.sleep(delay)
    logger.error(f"❌ 所有{max_retries}次重试都失败了")
    raise last_error

@app.middleware("http")
async def log_requests(request: Request, call_next):
    start_time = datetime.now()
    logger.info(f"{start_time.isoformat()} - {request.method} {request.url.path}")
    logger.info(f"请求头: {dict(request.headers)}")
    response = await call_next(request)
    process_time = (datetime.now() - start_time).total_seconds()
    logger.info(f"请求处理时间: {process_time:.3f}秒")
    logger.info(f"响应状态码: {response.status_code}")
    return response

@app.get("/health")
async def health_check():
    return {"status": "ok", "timestamp": datetime.now().isoformat()}

@app.get("/debug/config")
async def debug_config():
    return {
        "available_models": list(API_CONFIGS.keys()),
        "config_summary": {
            mid: {"name": c["name"], "type": c["type"], "api_url": c["api_url"]}
            for mid, c in API_CONFIGS.items()
        }
    }

@app.get("/v1/models")
async def list_models():
    model_list = [
        {
            "id": mid,
            "object": "model",
            "created": 1677610602,
            "owned_by": c["type"],
            "name": c.get("name", mid)
        }
        for mid, c in API_CONFIGS.items()
    ]
    return {"object": "list", "data": model_list}

# ------------------------------
# 阿里云百炼多模型支持
# ------------------------------
async def handle_dashscope_request(request_body: dict) -> Union[dict, StreamingResponse]:
    model = request_body.get('model', 'qwen3.5-plus')
    config = API_CONFIGS.get(model)

    if not config or config['type'] != 'dashscope':
        raise HTTPException(status_code=400, detail={"error": {"message": f"不支持的 DashScope 模型: {model}"}})

    actual_model = config.get('actual_model', model)
    logger.info(f'📡 路由到 阿里云百炼 API，模型: {model} → {actual_model}')

    async def make_request():
        # 1. 清理空 tools
        cleaned = request_body.copy()
        if "tools" in cleaned and isinstance(cleaned["tools"], list) and len(cleaned["tools"]) == 0:
            logger.info("🧹 阿里云：移除空 tools 参数")
            del cleaned["tools"]

        # 2. 切换为实际的模型名称
        cleaned["model"] = actual_model

        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            resp = await client.post(
                f"{config['api_url']}/chat/completions",
                json=cleaned,
                headers={
                    "Authorization": f"Bearer {config['api_key']}",
                    "Content-Type": "application/json"
                }
            )
            if resp.status_code >= 400:
                logger.error(f"🔴 阿里云真实错误返回: {resp.text}")
            resp.raise_for_status()
            return resp

    resp = await with_retry(make_request)
    logger.info(f'✅ 阿里云 API 响应状态: {resp.status_code}')

    if request_body.get('stream', False):
        logger.info('🔄 返回流式响应')
        headers = dict(resp.headers)
        headers.pop('content-length', None)
        headers.pop('content-encoding', None)
        async def gen():
            async for chunk in resp.aiter_bytes(chunk_size=8192):
                yield chunk
        return StreamingResponse(gen(), status_code=resp.status_code, headers=headers)
    else:
        logger.info('📦 返回非流式响应')
        return resp.json()

# ------------------------------
# 代理分发
# ------------------------------
async def handle_proxy(request_data: dict):
    model = request_data.get('model')
    logger.info(f'🎯 请求模型: {model}')
    if not model or model not in API_CONFIGS:
        raise HTTPException(status_code=400, detail={"error": {"message": f"不支持模型: {model}，支持的模型: {list(API_CONFIGS.keys())}"}})
    cfg = API_CONFIGS[model]
    if cfg['type'] == 'dashscope':
        return await handle_dashscope_request(request_data)
    else:
        raise HTTPException(status_code=500, detail={"error": {"message": f"未知类型: {cfg['type']}"}})

@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    try:
        body = await request.json()
        if 'model' not in body or 'messages' not in body:
            raise HTTPException(status_code=400, detail={"error": {"message": "缺少 model 或 messages"}})
        return await handle_proxy(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail={"error": {"message": "无效 JSON"}})

@app.post("/api/v1/chat/completions")
async def api_chat_completions(request: Request):
    body = await request.json()
    return await handle_proxy(body)

@app.post("/v1/messages")
async def messages(request: Request):
    body = await request.json()
    return await handle_proxy(body)

def main():
    logger.info('🚀 Xcode AI Proxy 启动')
    logger.info(f'📡 监听: http://{HOST}:{PORT}')
    for m, c in API_CONFIGS.items():
        logger.info(f"   ✅ {m} → {c['name']}")
    uvicorn.run("server_python:app", host=HOST, port=PORT, reload=False)

if __name__ == "__main__":
    main()