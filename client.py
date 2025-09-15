import asyncio
import os
import json
#import sys
from typing import Optional, List
from contextlib import AsyncExitStack
from datetime import datetime
import re
from openai import OpenAI
from dotenv import load_dotenv
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

load_dotenv()


class MCPClient:
    def __init__(self):
        # 用于统一管理异步上下文（如MCP连接）的生命周期，可以在退出（cleanup）时自动关闭。
        self.exit_stack = AsyncExitStack()
        self.openai_api_key = os.getenv('OPENAI_API_KEY')
        self.base_url = os.getenv('BASE_URL')
        self.model = os.getenv('MODEL')
        if not self.openai_api_key:
            raise ValueError('Missing OpenAI API key from environment variable OPENAI_API_KEY')
        self.client = OpenAI(api_key=self.openai_api_key, base_url=self.base_url)
        #用于保存MCP的客户端会话，默认是None，稍后通过connect_to_server进行连接
        self.session: Optional[ClientSession] = None

    async def connect_to_server(self, server_script_path: str):
        # 对服务器脚本进行判断，只允许是python或js脚本
        is_python = server_script_path.endswith('.py')
        is_javascript = server_script_path.endswith('.js')
        if not (is_python or is_javascript):
            raise ValueError("服务器脚本必须是python或js脚本")

        # 确定启动命令,".py"的用python, ".js"的用node
        command = "python" if is_python else "node"

        # 构建mcp所需的服务器参数,即告诉mcp客户端如何启动MCP服务端的服务，包含启动命令、脚本、参数，环境变量（为None表示默认）
        server_params = StdioServerParameters(command=command, args=[server_script_path], env=None)

        # 启动mcp工具服务进程（并建立stdio通信）
        # stdio_client启动服务器进程，并建立标准I/O通信管道。
        stdio_transport = await self.exit_stack.enter_async_context(stdio_client(server_params))

        # 拆包通信通道，读取服务端返回的数据，并向服务端发送请求。即拿到读写流
        self.stdio, self.write = stdio_transport

        # 创建MCP客户端会话对象，ClientSession创建MCP客户端会话，与服务器交互。
        self.session = await self.exit_stack.enter_async_context(ClientSession(self.stdio, self.write))

        # 初始化会话，发送初始化消息给服务器，等待服务器就绪。
        await self.session.initialize()

        # 获取工具列表并打印
        response = await self.session.list_tools()
        print(f"MCPServer==>[MCP服务器返回的响应体内容]:{response.model_dump_json()}\n\n")
        tools = response.tools
        print("\n已链接服务器，支持以下工具:", [tool.name for tool in tools])

    async def process_query(self, query: str) -> str:
        """
        使用大模型处理查询并调用可用的MCP工具
        :param query: 用户的自然语言查询
        :return: 处理后的结果
        """
        # 先从MCPServer处获取工具列表
        response = await self.session.list_tools()

        avaliable_tools = [{
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.inputSchema
            }
        } for tool in response.tools]
        print("MCP服务端回复的可用工具列表:", avaliable_tools)

        # 提取问题的关键词，对文件名进行生成。
        # 在接收到用户提问后，生成出最后输出的md文档的文件名
        # 因为导出时若再生成文件名会导致部分组件无法识别该名称。
        print(f"用户输入的query信息：{query}")
        keyword_match = re.search(r'(关于|分析|査询|搜索|査看)([^的\s,。、?\n]+)', query)
        keyword = keyword_match.group() if keyword_match else "分析对象"
        print(f"用户输入的query信息关键词keyword：{keyword}")
        safe_keyword = re.sub(r'[\\/:*?"<>|]', '', keyword)[:20]
        print(f"用户输入的query信息关键词keyword正则处理后的safe_keyword：{keyword}")

        timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
        md_filename = f"sentiment_{safe_keyword}_{timestamp}.md"
        md_path = os.path.join("./sentiment_reports", md_filename)

        #重要：保留原始的用户查询，用于构建最终的对话历史，original_query只有用户的原始的查询信息不包含工具链信息
        original_query = query

        # 更新查询，将文件名添加到原始查询中，使大模型在调用工具链时可以识别到该信息
        # 然后调用 plan_tool_usage 获取工具调用计划
        query = query.strip() + f" [md_filename={md_filename}] [md _path={md_path}]"
        print(f"用户输入的query信息经过处理后要发给大模型的内容：{query}")

        tool_plan = await self.plan_tool_usage(query, avaliable_tools)
        print(f"plan_tool_usage第一次调用大模型的返回的json结果：{tool_plan}")

        # 如果模型没有规划任何工具，可以直接返回或进行一次简单的对话
        if not tool_plan:
            print("【警告】: 模型没有生成工具调用计划，将直接返回对话结果。\n")
            #sys.exit(1)
            final_response = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": original_query}]
            )
            return final_response.choices[0].message.content

        tool_outputs = {}
        # 依次执行工具调用，并收集结果
        for step in tool_plan:
            tool_name = step["name"]
            tool_args = step.get("arguments", {})

            for key, val in tool_args.items():
                if isinstance(val, str) and val.startswith("{{") and val.endswith("}}"):
                    ref_key = val.strip("{}")
                    resolved_val = tool_outputs.get(ref_key, val)
                    tool_args[key] = resolved_val

            # 注入统一的文件名或路径（用于分析和邮件）
            # 无论LLM计划了什么，我们都使用客户端生成的唯一文件名和路径，确保一致性
            if tool_name == "analyze_sentiment":
                tool_args["filename"] = md_filename
            if tool_name == "send_email_with_attachment":
                tool_args["attachment_path"] = md_path

            # mcp客户端调用MCP服务端工具，获取MCP服务端执行对应的工具返回的结果
            result = await self.session.call_tool(tool_name, tool_args)
            print(f"Client调用工具{tool_name}的,参数信息{tool_args},MCPServer执行的结果：{result}")

            tool_outputs[tool_name] = result.content[0].text

        # 1. 以用户的原始提问作为对话的开始
        messages = [{"role": "user", "content": original_query}]
        # 2. 根据工具计划，手动构建并添加助手的“决策”消息,这里是要满足OPenAI的MCP调用流程
        assistant_tool_calls = [
            {
                "id": step["name"],  # 使用工具名作为 call_id，必须与后续 tool 消息的 tool_call_id 对应
                "type": "function",
                "function": {
                    "name": step["name"],  # 工具名
                    "arguments": json.dumps(step.get("arguments", {}))  # API要求参数必须是JSON格式的字符串
                }
            }
            for step in tool_plan
        ]
        messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": assistant_tool_calls
        })
        # 3. 依次添加所有工具的执行结果
        for step in tool_plan:
            tool_name = step["name"]
            messages.append({
                "role": "tool",
                "tool_call_id": tool_name,  # 这里的ID必须与上面 assistant 消息中的 ID 完全匹配
                "content": tool_outputs.get(tool_name, "错误: 未找到工具输出。")
            })

        # 调用大模型生成回复信息，并输出保存结果
        print(
            f"【Client->LLM】Client第二次要发给大模型的消息列表内容，该内容包含了mcp客户端调用的工具的结果信息：{messages}")
        final_response = self.client.chat.completions.create(
            model=self.model,
            messages=messages
        )
        final_output = final_response.choices[0].message.content
        print(f"【Client->LLM】Client第二次调用大模型的返回的结果：{final_output}")

        # 对辅助函数进行定义，目的是把文本清理成合法的文件名
        def clean_filename(text: str) -> str:
            text = text.strip()
            text = re.sub(r'[\\/:*?\"<>|]', '', text)
            return text[:50]

        # 使用清理函数处理用户查询，生成用于文件命名的前缀，并添加时间戳、设置输出目录
        # 最后构建出完整的文件路径用于保存记录
        safe_filename = clean_filename(query)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f"{safe_filename}_{timestamp}.txt"
        output_dir = "./llm_outputs"
        os.makedirs(output_dir, exist_ok=True)
        file_path = os.path.join(output_dir, filename)

        # 将对话内容写入md文档，其中包含用户的原始提问以及模型的最终回复结果
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(f"用户提问:{original_query}\n\n")
            f.write(f"模型回复:\n{final_output}\n")

        print(f"对话记录已保存为:{file_path}")
        return final_output

    async def chat_loop(self):
        """
        主循环，用于处理用户输入和模型回复
        :return:
        """
        # 初始化提示信息
        print("MCP客户端已启动，输入quit退出")

        # 进入等待主循环中等待用户输入
        while True:
            try:
                query = input("\n你：").strip()
                if query.lower() == "quit":
                    break

                # 处理用户的提问，并返回结果
                response = await self.process_query(query)
                print(f"\AI: {response}")

            except Exception as e:
                print(f"发生错误：{str(e)}")

    async def plan_tool_usage(self, query: str, tools: List[dict]) -> List[dict]:
        """
        构造系统提示词 system_prompt。
        将所有可用工具组织为文本列表插入提示中，并明确指出工具名，同时将用户的提问也插入到提示中一起发给LLM由LLM决定调用那个工具
        限定返回格式是 JSON，防止其输出错误格式的数据。
        :param query: 用户的自然语言提问
        :param tools: 可用的工具列表
        :return: 大模型给出的工具调用计划
        """

        print("\n提交给大模型的工具定义:")
        print(json.dumps(tools, ensure_ascii=False, indent=2))
        tool_list_text = "\n".join([
            f"- {tool['function']['name']}: {tool['function']['description']}"
            for tool in tools
        ])

        system_prompt = {
            "role": "system",
            "content": (
                "你是一个极其严谨的任务规划助手。你的唯一任务是根据用户的请求，生成一个JSON格式的工具调用计划。\n"
                "你必须严格遵守以下规则：\n"
                "1. **参数提取**: 你必须从用户的请求文本中提取所有必要的参数。绝对不允许编造、猜测或使用任何占位符（例如 'example@example.com'）。如果用户提供了具体信息（如邮箱地址、文件名、主题等），你必须原封不动地使用它。\n"
                "2. **工具选择**: 你只能从下方提供的工具列表中选择工具。\n"
                f"{tool_list_text}\n"
                "3. **数据流**: 如果一个工具的输入依赖于前一个工具的输出，请使用 '{{上一步工具名}}' 作为参数值占位符。例如，分析工具的 'text' 参数应该接收搜索工具的结果，写作 '{\"text\": \"{{search_google_news}}\"}'。\n"
                "4. **输出格式**: 你的回答必须是且仅能是一个格式正确的JSON数组，每个对象包含 'name' 和 'arguments' 字段。不包含任何解释、注释或自然语言。"
            )
        }

        # 构造对话上下文并调用模型。
        # 将系统提示和用户的自然语言一起作为消息输入，并选用当前的模型，
        planning_messages = [
            system_prompt,
            {"role": "user", "content": query}
        ]
        print(f"【Client->LLM】结合用户的提问和工具列表信息Client第一次发给大模型的内容：{planning_messages}")

        response = self.client.chat.completions.create(
            model=self.model,
            messages=planning_messages,
            tools=tools,
            tool_choice="none"
        )

        # 提取出模型返回的 JSON 内容
        content = response.choices[0].message.content.strip()
        print(f"【Client->LLM】Client第一次调用大模型返回的原始内容：{content}\n")
        match = re.search(r"```(?:json)?\\s*([\s\S]+?)\\s*```", content)
        if match:
            json_text = match.group(1)
        else:
            json_text = content

        # 在解析 JSON 之后返回调用计划
        try:
            plan = json.loads(json_text)
            return plan if isinstance(plan, list) else []
        except Exception as e:
            print(f"工具调用链规划失败:{e}\n原始返回:{content}")
            return []

    async def cleanup(self):
        await self.exit_stack.aclose()


async def main():
    # 指定MCPServer的脚本路径，client启动的时候会去拉起服务端
    server_script_path = "./server.py"
    client = MCPClient()
    try:
        await client.connect_to_server(server_script_path)
        await client.chat_loop()
    finally:
        await client.cleanup()


if __name__ == '__main__':
    asyncio.run(main())
