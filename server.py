import os
import json
import smtplib
from datetime import datetime
from email.message import EmailMessage

import httpx
from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv
from openai import OpenAI

# 加载环境变量
load_dotenv()

# 初始化MCP服务器
mcp_server = FastMCP("NewServer")


# @mcp_server.tool()是mcp框架的装饰器，表明这是一个MCP工具，之后是对这个工具功能的描述
@mcp_server.tool()
async def search_google_news(query: str) -> str:
    """
    使用Serper API(谷歌搜索)根据关键词搜索新闻内容，返回前面5条标题、描述和链接
    :param query: 搜索关键词，如"小米yu7"
    :return: 搜索结果的JSON字符串，包含标题、描述和链接
    """
    # 从环境变量中获取Serper API密钥
    api_key = os.getenv("SERPER_API_KEY")
    if not api_key:
        return "SERPER_API_KEY 环境变量未设置,请在.env文件中配置"

    # 设置请求参数并发送
    url = "https://google.serper.dev/news"
    headers = {
        "X-API-KEY": api_key,
        "Content-Type": "application/json"
    }
    payload = {"q": query}

    async with httpx.AsyncClient() as client:
        response = await client.post(url, headers=headers, json=payload)
        data = response.json()

    # 检查数据，并按照格式提取新闻，返回前5条新闻
    if "news" not in data:
        return "搜索引擎未找到相关新闻"

    articles = [
        {
            "title": item.get("title"),
            "description": item.get("snippet"),
            "url": item.get("link")
        } for item in data["news"][:5]
    ]

    # 将新闻结果以带有时间戳命名后的json格式文件的形式保存在本地指定的目录
    output_dir = "./search_news"
    os.makedirs(output_dir, exist_ok=True)
    filename = f"google_news_{datetime.now().strftime('%Y%m%d%H%M%S')}.json"
    filepath = os.path.join(output_dir, filename)

    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(articles, f, ensure_ascii=False)

    return json.dumps(articles, ensure_ascii=False)
    # return (
    #     f"已获取与[{query}]相关的前5条新闻：\n"
    #     f"{json.dumps(articles, ensure_ascii=False, indent=2)}\n"
    #     f"已经保存到：{filepath}"
    # )


@mcp_server.tool()
async def analyze_sentiment(text: str, filename: str) -> str:
    """
    对传入的一段文本内容进行情感分析，并保存为指定名称的MarkDown文件
    :param text: 待分析的文本内容 (应该是JSON格式的新闻列表)
    :param filename: 保存的MarkDown文件名
    :return: 完成的文件路径或错误信息
    """
    try:
        # 打印当前工作目录，用于调试
        print(f"当前工作目录: {os.getcwd()}")

        # 从环境中获取llm的配置
        openai_key = os.getenv("OPENAI_API_KEY")
        model = os.getenv("MODEL")
        base_url = os.getenv("BASE_URL")
        client = OpenAI(api_key=openai_key, base_url=base_url)

        # 预处理输入文本
        try:
            articles = json.loads(text)
            news_to_analyze = "\n\n".join(
                [f"标题: {article['title']}\n描述: {article.get('description', '')}" for article in articles])
        except json.JSONDecodeError:
            news_to_analyze = text

        prompt = f"请对以下新闻内容进行情绪倾向分析（正面/负面/中性），并对每条新闻逐一说明原因，最后进行总体总结。\n\n{news_to_analyze}"

        # 调用大模型
        print("正在调用大模型进行分析...")
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}]
        )
        result = response.choices[0].message.content.strip()
        print("大模型分析完成。")

        # 生成MarkDown内容
        markdown = f"""# 舆情分析报告
    **分析时间：** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    ---
    
    ## 原始新闻内容
    {news_to_analyze}
    
    ---
    
    ## 分析结果
    {result}
    """
        # 准备文件路径并写入
        output_dir = "./sentiment_reports"
        os.makedirs(output_dir, exist_ok=True)  # 确保目录存在

        if not filename:
            filename = f"sentiment_{datetime.now().strftime('%Y%m%d%H%M%S')}.md"
        else:
            filename = os.path.basename(filename)

        file_path = os.path.join(output_dir, filename)

        print(f"准备写入文件到: {os.path.abspath(file_path)}")
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(markdown)
            # 强制将Python的内部缓冲区刷新到操作系统
            f.flush()
            # 强制操作系统将文件内容从内存写入物理磁盘
            os.fsync(f.fileno())
        print("文件写入成功！")

        # 所有操作成功后，返回文件路径
        return file_path

        # --- except 块现在能捕获包括文件写入在内的所有错误 ---
    except Exception as e:
        error_message = f"在 analyze_sentiment 工具中发生严重错误: {str(e)}"
        print(error_message)
        return error_message


@mcp_server.tool()
async def send_email_with_attachment(to: str, subject: str, body: str, attachment_path: str) -> str:
    """
    发送邮件，包含文本内容和MarkDown文件附件
    :param to: 收件人邮箱
    :param subject: 邮件主题
    :param body: 邮件正文
    :param attachment_path: 附件的完整路径
    :return: 发送状态
    """

    # 从环境变量中获取SMTP配置
    smtp_server = os.getenv("SMTP_SERVER")
    smtp_port = int(os.getenv("SMTP_PORT"))
    smtp_user = os.getenv("SMTP_USER")
    smtp_password = os.getenv("SMTP_PASS")

    # 获取附件文件的路径，并进行检查是否存在
    # 直接使用传入的完整路径进行检查
    if not os.path.exists(attachment_path):
        return f"文件 {attachment_path} 不存在"

    # 构建邮件内容
    msg = EmailMessage()
    msg["From"] = smtp_user
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    # 添加MarkDown文件附件
    try:
        with open(attachment_path, "rb") as f:
            file_data = f.read()
            file_name = os.path.basename(attachment_path)
            msg.add_attachment(file_data, maintype="application", subtype="octet-stream", filename=file_name)
    except Exception as e:
        return f"读取文件 {attachment_path} 失败: {str(e)}"


    # 发送邮件
    try:
        with smtplib.SMTP_SSL(smtp_server, smtp_port) as server:
            server.login(smtp_user, smtp_password)
            server.send_message(msg)
        return f"邮件已发送给{to}成功,附件路径：{attachment_path}"
    except Exception as e:
        return f"邮件发送给{to}失败: {str(e)}"


if __name__ == "__main__":
    mcp_server.run(transport="stdio")
