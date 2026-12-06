"""XML 工具标签：提取、剥离、未闭合。"""

from app.xml_tools import clean_output, parse_xml_tools


def test_strip_save_memory():
    r = parse_xml_tools("今天吃了白米饭 <save_memory>用户提过爱吃白米饭</save_memory> 好吃")
    assert r.text == "今天吃了白米饭  好吃"
    assert len(r.by_tag("save_memory")) == 1
    assert r.by_tag("save_memory")[0].content == "用户提过爱吃白米饭"


def test_multiple_tags():
    raw = """
    <draw>一只鲸鱼，水彩</draw>
    画好了
    <save_memory>用户喜欢鲸鱼</save_memory>
    """
    r = parse_xml_tools(raw)
    assert "画好了" in r.text
    assert "<draw>" not in r.text
    assert "<save_memory>" not in r.text
    assert r.by_tag("draw")[0].content.startswith("一只鲸鱼")
    assert r.by_tag("save_memory")[0].content == "用户喜欢鲸鱼"


def test_unclosed_trailing():
    r = parse_xml_tools("好的 <save_memory>用户叫小明")
    assert r.text == "好的"
    assert r.by_tag("save_memory")[0].content == "用户叫小明"


def test_unclosed_multiline():
    r = parse_xml_tools("回复正文\n<draw>\n一只猫\n在晒太阳\n")
    assert r.text.strip() == "回复正文"
    assert "一只猫" in r.by_tag("draw")[0].content


def test_case_insensitive_and_newlines():
    r = parse_xml_tools("hi <SAVE_MEMORY>\n  爱吃米饭 \n</SAVE_MEMORY>\nbye")
    assert "hi" in r.text
    assert "bye" in r.text
    assert "爱吃米饭" not in r.text
    assert r.by_tag("save_memory")[0].content == "爱吃米饭"


def test_no_tags():
    assert parse_xml_tools("纯文本回复").text == "纯文本回复"
    assert parse_xml_tools("").text == ""


def test_extra_blank_lines_cleaned():
    r = parse_xml_tools("a\n\n\n\n<save_memory>x</save_memory>\n\n\n\nb")
    assert "\n\n\n" not in r.text


def test_clean_output():
    assert clean_output("话 <draw>提示词</draw>") == "话"


def test_delete_memory():
    r = parse_xml_tools("好的 <delete_memory>怕辣</delete_memory>")
    assert r.by_tag("delete_memory")[0].content == "怕辣"
    assert "怕辣" not in r.text
