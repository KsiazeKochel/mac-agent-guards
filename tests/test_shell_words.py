import unittest

import support  # noqa: F401  (puts scripts/ on sys.path)
from shell_words import segments


class SegmentsTest(unittest.TestCase):
    def test_simple_command(self):
        self.assertEqual(segments("ls -la /tmp"), [["ls", "-la", "/tmp"]])

    def test_control_operators_split_commands(self):
        self.assertEqual(segments("a && b || c; d | e & f"), [["a"], ["b"], ["c"], ["d"], ["e"], ["f"]])

    def test_quotes_are_removed_and_keep_operators_inside(self):
        self.assertEqual(segments("echo 'a; b' \"c && d\" e\\ f"), [["echo", "a; b", "c && d", "e f"]])

    def test_command_substitution_is_parsed_and_outer_word_continues(self):
        segs = segments("echo $(make build) done")
        self.assertIn(["echo", "$(...)", "done"], segs)
        self.assertIn(["make", "build"], segs)

    def test_substitution_inside_double_quotes(self):
        self.assertIn(["npm", "ci"], segments('echo "x $(npm ci) y"'))

    def test_backticks(self):
        self.assertIn(["whoami"], segments("echo `whoami`"))

    def test_process_substitution(self):
        segs = segments("diff <(ls a) <(ls b)")
        self.assertIn(["ls", "a"], segs)
        self.assertIn(["ls", "b"], segs)

    def test_comment_does_not_hide_the_next_line(self):
        self.assertEqual(segments("ls # rm -rf build\nmake"), [["ls"], ["make"]])

    def test_quoted_heredoc_body_is_data(self):
        cmd = "cat > notes.md <<'EOF'\n- first item\nnpm ci\n$(make)\nEOF\nls"
        self.assertEqual(segments(cmd), [["cat", ">", "notes.md", "<<", "EOF"], ["ls"]])

    def test_unquoted_heredoc_body_is_scanned_for_substitutions_only(self):
        segs = segments("cat <<EOF\nplain text here\nvalue: $(make x)\nEOF")
        self.assertIn(["make", "x"], segs)
        self.assertNotIn(["plain", "text", "here"], segs)

    def test_heredoc_with_tab_stripping(self):
        self.assertEqual(segments("cat <<-EOF\n\tbody line\n\tEOF\necho done"),
                         [["cat", "<<-", "EOF"], ["echo", "done"]])

    def test_line_continuation(self):
        self.assertEqual(segments("ls \\\n  -la"), [["ls", "-la"]])

    def test_arithmetic_is_not_a_command(self):
        self.assertEqual(segments("echo $((1 + 2))"), [["echo", "$((1 + 2))"]])

    def test_redirections_are_separate_words(self):
        self.assertEqual(segments("cmd 2>&1 >/dev/null"), [["cmd", "2", ">&", "1", ">", "/dev/null"]])

    def test_unbalanced_input_raises(self):
        for bad in ("echo 'open", 'echo "open', "echo $(ls", "echo `ls"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    segments(bad)


if __name__ == "__main__":
    unittest.main()
