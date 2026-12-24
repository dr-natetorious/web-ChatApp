"""
FastAPI router for OpenAI-compatible chat completions using AWS Bedrock.
Supports both regular and streaming responses via SSE.
"""

import boto3
import json
import uuid
import time
import logging
import asyncio
from datetime import datetime
from fastapi import APIRouter, HTTPException, Depends
from fastapi.responses import StreamingResponse
from typing import AsyncGenerator

from core.models import (
    ChatMessage,
    ChatCompletionRequest,
    ChatCompletionChoice,
    ChatCompletionUsage,
    ChatCompletionResponse,
    ChatCompletionStreamResponse,
    ChatCompletionStreamChoice,
    ChatCompletionStreamChoiceDelta
)
from core.models import Tool
from core.llm import create_llm
from core.utils import parse_tool_call, parse_server_call, estimate_tokens
from api.dependencies import policy_dependency
from tools.policy import OperationToolingPolicy
from tools.toolbelt import get_toolbelt
from tools.databricks import server as databricks_server
from tools.snowflake import server as snowflake_server

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize Bedrock client
bedrock_client = boto3.client('bedrock-runtime')

# Upper bound on server tool calls per request
MAX_TOOL_ROUNDS = 5

# Create router
router = APIRouter(tags=["chat"])


@router.post("/chat/completions")
async def create_chat_completion(
    request: ChatCompletionRequest,
    operation_policy: OperationToolingPolicy = Depends(policy_dependency)
):
    """Create a chat completion using AWS Bedrock with optional streaming."""
    
    if request.stream:
        return StreamingResponse(
            stream_chat_completion(request, operation_policy),
            media_type="text/plain",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no"
            }
        )
    else:
        # Collect streaming response into a single response
        return await collect_streaming_response(request, operation_policy)


async def stream_chat_completion(
    request: ChatCompletionRequest, 
    operation_policy: OperationToolingPolicy
) -> AsyncGenerator[str, None]:
    """Stream chat completion tokens via Server-Sent Events."""
    
    try:
        # Create appropriate LLM instance to resolve model alias
        llm = create_llm(request.model)
        
        # Use request parameters with defaults
        max_tokens = request.max_tokens or 1000
        temperature = request.temperature or 0.7
        top_p = request.top_p or 1.0
        
        # Inject server-side tools (server.*) using the Toolbelt
        try:
            toolbelt = get_toolbelt(operation_policy)
            server_tools = toolbelt.available_tools()
            if server_tools:
                tools_list = request.tools or []
                # rename server tools to server.<name> already done by toolbelt
                tools_list.extend(server_tools)
                request.tools = tools_list
        except Exception:
            logger.debug("Failed to inject server-side tools; continuing without them")

        # Format messages using LLM-specific logic (same as non-streaming)
        payload = llm.format_messages(
            request.messages, 
            max_tokens, 
            temperature, 
            top_p, 
            request.stop,
            request.tools
        )
        
        logger.info(f"Streaming with resolved model: {llm.model_id}")
        logger.debug(f"Streaming payload: {json.dumps(payload, indent=2)}")
        
        # Call Bedrock with invoke_model_with_response_stream (same as Llama formatting)
        response = bedrock_client.invoke_model_with_response_stream(
            modelId=llm.model_id,
            body=json.dumps(payload),
            contentType="application/json",
            accept="application/json"
        )
        
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created = int(time.time())
        
        logger.info(f"Started streaming with completion_id: {completion_id}")
        
        # Send initial chunk with role
        initial_chunk = ChatCompletionStreamResponse(
            id=completion_id,
            object="chat.completion.chunk",
            created=created,
            model=request.model,
            choices=[
                ChatCompletionStreamChoice(
                    index=0,
                    delta=ChatCompletionStreamChoiceDelta(role="assistant"),
                    finish_reason=None
                )
            ]
        )
        yield f"data: {initial_chunk.model_dump_json()}\n\n"

        def content_chunk(text):
            chunk_response = ChatCompletionStreamResponse(
                id=completion_id,
                object="chat.completion.chunk",
                created=created,
                model=request.model,
                choices=[
                    ChatCompletionStreamChoice(
                        index=0,
                        delta=ChatCompletionStreamChoiceDelta(content=text),
                        finish_reason=None
                    )
                ]
            )
            return f"data: {chunk_response.model_dump_json()}\n\n"

        # Stream content chunks - handle invoke_model_with_response_stream format.
        # One pass per model invocation: a server tool call ends the pass and
        # re-invokes the model with the tool result.
        tool_rounds = 0
        while True:
            # Cumulative text not yet consumed by a tool block, and the full turn
            output_buffer = ""
            round_text = ""
            tool_result = None
            finish_reason = None

            for event in response['body']:
                chunk = event.get('chunk')
                if not chunk or not chunk.get('bytes'):
                    continue
                chunk_data = json.loads(chunk['bytes'].decode())
                logger.debug(f"Received streaming chunk: {chunk_data}")

                # Extract content based on model type
                content = ""

                # For Llama models
                if 'generation' in chunk_data:
                    content = chunk_data.get('generation', '')
                    if chunk_data.get('stop_reason'):
                        finish_reason = "stop"

                # For Nova models
                elif 'contentBlockDelta' in chunk_data:
                    content = chunk_data['contentBlockDelta'].get('delta', {}).get('text', '')
                elif 'messageStop' in chunk_data:
                    finish_reason = "stop"

                if content:
                    output_buffer += content
                    round_text += content

                    # Check for TOOL_START...TOOL_END blocks in the accumulated buffer
                    parsed = parse_tool_call(output_buffer)
                    func_name = parsed['function'].get('name', '') if parsed else ''
                    supported = False
                    if func_name:
                        output_buffer = output_buffer[output_buffer.find('TOOL_END') + len('TOOL_END'):]
                        toolbelt_local = get_toolbelt(operation_policy)
                        try:
                            for t in toolbelt_local.available_tools():
                                tname = t.function.get('name')
                                if tname and (tname == func_name or tname == f"server.{func_name}" or func_name == tname.split('.', 1)[-1]):
                                    supported = True
                                    break
                        except Exception:
                            supported = False

                    if supported and tool_rounds < MAX_TOOL_ROUNDS:
                        try:
                            args = json.loads(parsed['function'].get('arguments', '{}'))
                        except Exception:
                            args = {}
                        try:
                            tool_result = await toolbelt_local.execute_tool(func_name, args)
                        except Exception as e:
                            tool_result = {"success": False, "error": str(e)}
                        break

                    # Plain text and client-side tool blocks pass through unchanged
                    yield content_chunk(content)

                if finish_reason:
                    break

            if tool_result is not None:
                tool_rounds += 1
                result_json = json.dumps(tool_result)
                yield content_chunk(f"TOOL_RESULT_START\n{result_json}\nTOOL_RESULT_END")
                request.messages.append(ChatMessage(role='assistant', content=round_text))
                request.messages.append(ChatMessage(role='user', content=f"TOOL_RESULT:\n{result_json}\nTOOL_RESULT_END"))
                payload = llm.format_messages(
                    request.messages,
                    max_tokens,
                    temperature,
                    top_p,
                    request.stop,
                    request.tools
                )
                logger.debug("Re-invoking model with tool result appended to messages")
                response = bedrock_client.invoke_model_with_response_stream(
                    modelId=llm.model_id,
                    body=json.dumps(payload),
                    contentType="application/json",
                    accept="application/json"
                )
                continue

            if finish_reason:
                final_chunk = ChatCompletionStreamResponse(
                    id=completion_id,
                    object="chat.completion.chunk",
                    created=created,
                    model=request.model,
                    choices=[
                        ChatCompletionStreamChoice(
                            index=0,
                            delta=ChatCompletionStreamChoiceDelta(),
                            finish_reason=finish_reason
                        )
                    ]
                )
                yield f"data: {final_chunk.model_dump_json()}\n\n"
            break

        # Send final [DONE] message
        yield "data: [DONE]\n\n"
        
    except Exception as e:
        logger.error(f"Streaming error: {e}", exc_info=True)
        
        # Send error chunk
        error_chunk = ChatCompletionStreamResponse(
            id=f"chatcmpl-{uuid.uuid4().hex[:12]}",
            object="chat.completion.chunk",
            created=int(time.time()),
            model=request.model,
            choices=[
                ChatCompletionStreamChoice(
                    index=0,
                    delta=ChatCompletionStreamChoiceDelta(),
                    finish_reason="error"
                )
            ]
        )
        yield f"data: {error_chunk.model_dump_json()}\n\n"
        yield "data: [DONE]\n\n"


async def collect_streaming_response(
    request: ChatCompletionRequest, 
    operation_policy: OperationToolingPolicy
) -> ChatCompletionResponse:
    """Collect streaming response into a single non-streaming response."""
    
    try:
        content_parts = []
        completion_id = None
        created = None
        finish_reason = "stop"
        
        # Collect all streaming chunks
        async for chunk_data in stream_chat_completion(request, operation_policy):
            if chunk_data.startswith("data: "):
                data = chunk_data[6:].strip()
                
                if data == "[DONE]":
                    break
                
                try:
                    chunk = json.loads(data)
                    if not completion_id:
                        completion_id = chunk.get("id")
                        created = chunk.get("created")
                    
                    choice = chunk.get("choices", [{}])[0]
                    delta = choice.get("delta", {})
                    
                    # Collect content
                    if delta.get("content"):
                        content_parts.append(delta["content"])
                    
                    # Update finish reason
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
                        
                except json.JSONDecodeError:
                    continue
        
        # Join all content parts
        full_content = "".join(content_parts)
        
        # Create non-streaming response
        return ChatCompletionResponse(
            id=completion_id or f"chatcmpl-{uuid.uuid4().hex[:12]}",
            object="chat.completion",
            created=created or int(time.time()),
            model=request.model,
            choices=[
                ChatCompletionChoice(
                    index=0,
                    message=ChatMessage(role="assistant", content=full_content),
                    finish_reason=finish_reason
                )
            ],
            usage=ChatCompletionUsage(
                prompt_tokens=0,  # Would need to calculate
                completion_tokens=0,  # Would need to calculate  
                total_tokens=0
            )
        )
        
    except Exception as e:
        logger.error(f"Error collecting streaming response: {e}")
        raise HTTPException(status_code=500, detail=f"Internal server error: {str(e)}")


@router.get("/models")
async def list_models():
    """List available models."""
    models = []
    available_models = ["llama", "nova"]
    
    for model_name in available_models:
        models.append({
            "id": model_name,
            "object": "model",
            "created": int(datetime.now().timestamp()),
            "owned_by": "bedrock"
        })
    
    return {
        "object": "list",
        "data": models
    }


@router.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy", "service": "bedrock-openai-proxy"}