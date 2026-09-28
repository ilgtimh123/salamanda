import unittest
from html.parser import HTMLParser
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONTENT = (ROOT / "extensions" / "salamanda-worker-controller" / "content_script.js").read_text(encoding="utf-8")
FIXTURE = (ROOT / "tests" / "fixtures" / "chatgpt_completed_turn_observed.html").read_text(encoding="utf-8")
NONCE = "W00:1790565780178:c0be03a3-b9f9-4c7b-a494-06391664ee13"


class Node:
    def __init__(self, tag="root", attrs=None, parent=None):
        self.tag = tag
        self.attrs = dict(attrs or [])
        self.parent = parent
        self.children = []
        self.text = ""

    def all_text(self):
        return self.text + "".join(child.all_text() for child in self.children)


class TreeParser(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.root = Node()
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        self.stack[-1].text += data


def walk(node):
    yield node
    for child in node.children:
        yield from walk(child)


def attr(node, name, value=None):
    if name not in node.attrs:
        return False
    return value is None or node.attrs.get(name) == value


def ancestor_with(node, name):
    current = node.parent
    while current:
        if attr(current, name):
            return current
        current = current.parent
    return None


class BrowserCompletionFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        parser = TreeParser()
        parser.feed(FIXTURE)
        cls.nodes = list(walk(parser.root))

    def test_observed_nonce_is_inside_real_user_bubble_and_turn_root(self):
        user = next(
            node for node in self.nodes
            if attr(node, "data-user-message-bubble", "true") and NONCE in node.all_text()
        )
        turn = ancestor_with(user, "data-turn-key")
        self.assertIsNotNone(turn)
        self.assertEqual(turn.attrs["data-turn-key"], "a8c7bbb6-ae25-472f-a1f8-07500e1524e3")

    def test_observed_assistant_response_is_in_same_turn(self):
        user = next(node for node in self.nodes if attr(node, "data-user-message-bubble", "true"))
        turn = ancestor_with(user, "data-turn-key")
        assistant = next(
            node for node in walk(turn)
            if node.attrs.get("data-content-search-unit-key", "").endswith(":assistant")
        )
        markdown = next(node for node in walk(assistant) if attr(node, "data-markdown-text-style", "assistant-message"))
        self.assertIn("Đã thực thi bootstrap W00", markdown.all_text())

    def test_observed_completed_response_has_post_generation_actions(self):
        assistant = next(
            node for node in self.nodes
            if node.attrs.get("data-content-search-unit-key", "").endswith(":assistant")
        )
        labels = {
            node.attrs.get("aria-label")
            for node in walk(assistant)
            if node.tag == "button" and node.attrs.get("aria-label")
        }
        self.assertTrue({"Copy", "Rate response", "Read aloud", "Regenerate response"}.issubset(labels))

    def test_detector_uses_observed_current_dom_contract(self):
        self.assertIn("[data-content-search-unit-key$=':assistant']", CONTENT)
        self.assertIn("[data-markdown-text-style='assistant-message']", CONTENT)
        self.assertIn("button[aria-label='Regenerate response']", CONTENT)
        self.assertIn("function turnHasCompletedAssistantResponse(turnRoot)", CONTENT)
        self.assertIn("detectorVersion: DETECTOR_VERSION", CONTENT)

    def test_completion_remains_fail_closed(self):
        self.assertNotIn("return nonceSeen(nonce) && !isGenerating()", CONTENT)
        self.assertIn("comesAfter(nonceNode, candidate)", CONTENT)
        self.assertIn("!isGenerating()", CONTENT)


if __name__ == "__main__":
    unittest.main()
