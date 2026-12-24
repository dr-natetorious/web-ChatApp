import json
import time

from playwright.sync_api import expect


def _chat(request_ctx, server, content, model="llama", **extra):
    messages = extra.pop("messages", [{"role": "user", "content": content}])
    r = request_ctx.post(f"{server}/v1/chat/completions", data={"model": model, "messages": messages})
    return r.json()["choices"][0]["message"]["content"]


def _payloads(request_ctx, server):
    return request_ctx.get(f"{server}/_payloads").json()


def test_requests_do_not_block_on_unreachable_trace_collector(server, page):
    start = time.monotonic()
    for _ in range(3):
        assert page.request.get(f"{server}/api/health", timeout=120_000).ok
    assert time.monotonic() - start < 5


def test_html_pages_render(server, page):
    for path in ["/", "/dashboard", "/accounts", "/prompt"]:
        assert page.request.get(server + path, timeout=120_000).status == 200, path


def test_server_tool_result_reaches_the_model_and_its_answer_is_returned(server, page):
    reply = _chat(page.request, server, "use-tool")
    assert "TOOL_RESULT_START" in reply
    assert reply.endswith("FINAL-ANSWER")
    assert "TOOL_RESULT" in _payloads(page.request, server)[-1]["prompt"]


def test_client_tool_block_is_streamed_exactly_once(server, page):
    reply = _chat(page.request, server, "client-tool")
    assert reply.count("TOOL_START") == 1
    block = reply.split("TOOL_START")[1].split("TOOL_END")[0]
    assert json.loads(block)["name"] == "render_table"


def test_callers_system_prompt_reaches_the_model(server, page):
    _chat(page.request, server, None, messages=[
        {"role": "system", "content": "SPEAK-LIKE-A-PIRATE"},
        {"role": "user", "content": "hi"},
    ])
    assert "SPEAK-LIKE-A-PIRATE" in _payloads(page.request, server)[-1]["prompt"]


def test_nova_reply_is_not_empty_and_has_no_system_role_message(server, page):
    assert _chat(page.request, server, "hi", model="nova") == "nova says hi"
    payload = _payloads(page.request, server)[-1]
    assert all(m["role"] != "system" for m in payload["messages"])
    assert payload["system"]


def test_chat_widget_talks_to_its_own_origin_and_sends_history(server, page):
    bodies = []
    page.on("request", lambda r: bodies.append(r.post_data_json) if r.url.endswith("/chat/completions") else None)
    page.goto(server + "/", wait_until="domcontentloaded")
    page.wait_for_function("() => document.querySelector('chitchat-component')?.isInitialized")
    widget = "document.querySelector('chitchat-component')"
    page.evaluate(f"() => {widget}.sendMessage('first question')")
    page.wait_for_function(f"() => {widget}.querySelector('chat-messages').innerText.includes('Hello there')")
    page.evaluate(f"() => {widget}.sendMessage('second question')")
    deadline = time.monotonic() + 20
    while len(bodies) < 2 and time.monotonic() < deadline:
        page.wait_for_timeout(100)
    sent = [(m["role"], m["content"]) for m in bodies[1]["messages"]]
    assert sent.count(("user", "second question")) == 1
    assert sent.count(("user", "first question")) == 1
    assert ("assistant", "Hello there") in sent


def test_streaming_client_keeps_tokens_split_across_network_reads(server, page):
    page.goto(server + "/", wait_until="domcontentloaded")
    page.wait_for_function("() => window.OpenAIClient !== undefined || typeof OpenAIClient !== 'undefined'")
    text = page.evaluate("""async () => {
        const frame = t => 'data: ' + JSON.stringify({choices: [{delta: {content: t}}]}) + '\\n\\n';
        const bytes = new TextEncoder().encode(frame('héllo ') + frame('world') + 'data: [DONE]\\n\\n');
        window.fetch = async () => new Response(new ReadableStream({
            start(c) {
                for (let i = 0; i < bytes.length; i += 7) c.enqueue(bytes.slice(i, i + 7));
                c.close();
            }
        }));
        return await new OpenAIClient('/v1').streamChatCompletion([], {model: 'llama'});
    }""")
    assert text == "héllo world"


def test_pages_load_without_script_errors(server, page):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    for path in ["/", "/prompt"]:
        page.goto(server + path, wait_until="domcontentloaded")
        page.wait_for_timeout(1500)
    assert errors == []


def test_plain_text_reply_is_returned(server, page):
    assert _chat(page.request, server, "hi") == "Hello there"
