import ast
import unittest
from pathlib import Path


class ZeroTkinterTests(unittest.TestCase):
    def test_no_python_file_imports_tkinter_or_app_gui(self) -> None:
        root = Path(__file__).resolve().parents[1]
        offenders: list[str] = []
        for folder in ("app", "scripts", "tests"):
            for py_file in (root / folder).rglob("*.py"):
                if py_file.name == "test_zero_tkinter_imports.py":
                    continue
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name == "tkinter" or alias.name.startswith(("tkinter.", "app.gui")):
                                offenders.append(f"{py_file.relative_to(root)}:{node.lineno}")
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        if node.module == "tkinter" or node.module.startswith(("tkinter.", "app.gui")):
                            offenders.append(f"{py_file.relative_to(root)}:{node.lineno}")
        self.assertEqual(offenders, [], f"残留 tkinter/app.gui 引用: {offenders}")


if __name__ == "__main__":
    unittest.main()
