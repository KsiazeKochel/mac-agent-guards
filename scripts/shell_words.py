"""Small shell tokenizer shared by the Bash guards.

segments(command) splits a Bash command into simple commands ("segments"). Each segment is a list of words
with quotes removed, roughly the way a POSIX shell sees them before running anything. It is only as complete
as the guards need, and it errs on the side of reporting more commands, not fewer:

- control operators (; & && || | |& ;; newline ( )) end a segment;
- command substitutions $(...) and `...` and process substitutions <(...) >(...) are parsed recursively,
  also inside double quotes and unquoted here-documents; their commands come back as extra segments;
- a comment (# at the start of a word, outside quotes) runs to the end of its line;
- a here-document body is data, not commands: with a quoted delimiter (<<'EOF') it is skipped, with an
  unquoted one it is only scanned for command substitutions;
- redirection operators come back as separate words (">", ">>", "2>&1" gives "2", ">&", "1").

Unbalanced quotes or substitutions raise ValueError. Each caller decides whether that blocks or passes.
"""

REDIRECTS = ("<<<", "<<-", "&>>", ">>", "<<", ">&", "<&", "<>", ">|", "&>", ">", "<")
CONTROL = ("&&", "||", ";;", "|&", ";", "&", "|", "(", ")", "\n")
MAX_DEPTH = 20


def segments(command):
    """List of segments (lists of words) in `command`, including commands inside substitutions."""
    return _Parser(command, 0).run()


def _skip_double(text, j):
    """Index just after the double-quoted string that starts at text[j] == '"', or -1."""
    j += 1
    while j < len(text):
        c = text[j]
        if c == "\\":
            j += 2
            continue
        if c == '"':
            return j + 1
        j += 1
    return -1


def _find_close(text, k):
    """Index of the ")" that closes a "(" just before text[k], skipping quotes and escapes; -1 if none."""
    depth = 1
    j = k
    while j < len(text):
        c = text[j]
        if c == "\\":
            j += 2
            continue
        if c == "'":
            e = text.find("'", j + 1)
            if e < 0:
                return -1
            j = e + 1
            continue
        if c == '"':
            e = _skip_double(text, j)
            if e < 0:
                return -1
            j = e
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return -1


def _find_backtick(text, k):
    """Index of the unescaped backtick that closes the one at text[k - 1]; -1 if none."""
    j = k
    while j < len(text):
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == "`":
            return j
        j += 1
    return -1


class _Parser:
    def __init__(self, text, depth):
        if depth > MAX_DEPTH:
            raise ValueError("command substitutions nested too deeply")
        self.s = text
        self.n = len(text)
        self.i = 0
        self.depth = depth
        self.found = []           # finished segments
        self.cur = []             # words of the segment being read
        self.word = None          # word being read; None between words
        self.quoted = False       # the current word used quotes or a backslash
        self.want_delim = None    # "<<" or "<<-" waiting for its delimiter word
        self.heredocs = []        # (delimiter, quoted, strip_tabs) waiting for the next newline

    # -- words and segments ---------------------------------------------------------------------------
    def _add(self, text):
        self.word = (self.word or "") + text

    def _end_word(self):
        if self.word is None:
            return
        if self.want_delim is not None:
            self.heredocs.append((self.word, self.quoted, self.want_delim == "<<-"))
            self.want_delim = None
        self.cur.append(self.word)
        self.word = None
        self.quoted = False

    def _end_segment(self):
        self._end_word()
        if self.cur:
            self.found.append(self.cur)
        self.cur = []

    def _nested(self, inner):
        self.found.extend(_Parser(inner, self.depth + 1).run())

    # -- main loop ------------------------------------------------------------------------------------
    def run(self):
        while self.i < self.n:
            s, i = self.s, self.i
            c = s[i]
            if c in " \t\r":
                self._end_word()
                self.i += 1
            elif c == "\\":
                self._backslash()
            elif c == "'":
                self._single()
            elif c == '"':
                self._double()
            elif c == "#" and self.word is None:
                j = s.find("\n", i)
                self.i = self.n if j < 0 else j   # the newline itself is handled as a control operator
            elif s.startswith("$((", i):
                self._arithmetic()
            elif s.startswith("$(", i):
                self._substitution(i + 2)
            elif c in "<>" and s.startswith("(", i + 1) and self.word is None:
                self._substitution(i + 2)          # process substitution
            elif c == "`":
                self._backticks()
            elif not self._operator():
                self._add(c)
                self.i += 1
        if self.want_delim is not None:
            raise ValueError("here-document without a delimiter")
        self._end_segment()
        return self.found

    def _backslash(self):
        s, i = self.s, self.i
        if i + 1 < self.n:
            if s[i + 1] == "\n":
                self.i += 2                        # line continuation
                return
            self._add(s[i + 1])
            self.quoted = True
            self.i += 2
        else:
            self._add("\\")
            self.i += 1

    def _single(self):
        j = self.s.find("'", self.i + 1)
        if j < 0:
            raise ValueError("unterminated single quote")
        self._add(self.s[self.i + 1:j])
        self.quoted = True
        self.i = j + 1

    def _double(self):
        s = self.s
        self._add("")
        self.quoted = True
        self.i += 1
        while self.i < self.n:
            i = self.i
            c = s[i]
            if c == '"':
                self.i += 1
                return
            if c == "\\" and i + 1 < self.n:
                nxt = s[i + 1]
                if nxt == "\n":
                    self.i += 2
                elif nxt in '$`"\\':
                    self._add(nxt)
                    self.i += 2
                else:
                    self._add("\\")
                    self.i += 1
            elif s.startswith("$((", i):
                self._arithmetic()
            elif s.startswith("$(", i):
                self._substitution(i + 2)
            elif c == "`":
                self._backticks()
            else:
                self._add(c)
                self.i += 1
        raise ValueError("unterminated double quote")

    def _arithmetic(self):
        close = _find_close(self.s, self.i + 2)
        if close < 0:
            raise ValueError("unterminated arithmetic expansion")
        self._add(self.s[self.i:close + 1])
        self.i = close + 1

    def _substitution(self, start):
        close = _find_close(self.s, start)
        if close < 0:
            raise ValueError("unterminated command substitution")
        self._nested(self.s[start:close])
        self._add("$(...)")
        self.i = close + 1

    def _backticks(self):
        close = _find_backtick(self.s, self.i + 1)
        if close < 0:
            raise ValueError("unterminated backtick")
        self._nested(self.s[self.i + 1:close].replace("\\`", "`"))
        self._add("$(...)")
        self.i = close + 1

    def _operator(self):
        s, i = self.s, self.i
        for op in REDIRECTS:
            if s.startswith(op, i):
                self._end_word()
                self.cur.append(op)
                self.i += len(op)
                if op in ("<<", "<<-"):
                    self.want_delim = op
                return True
        for op in CONTROL:
            if s.startswith(op, i):
                if self.want_delim is not None and self.word is None:
                    raise ValueError("here-document without a delimiter")
                self._end_segment()
                self.i += len(op)
                if op == "\n" and self.heredocs:
                    self._heredoc_bodies()
                return True
        return False

    def _heredoc_bodies(self):
        s = self.s
        for delim, quoted, strip_tabs in self.heredocs:
            while self.i < self.n:
                j = s.find("\n", self.i)
                end = self.n if j < 0 else j
                line = s[self.i:end]
                self.i = self.n if j < 0 else j + 1
                if (line.lstrip("\t") if strip_tabs else line) == delim:
                    break
                if not quoted:
                    self._scan_substitutions(line)
        self.heredocs = []

    def _scan_substitutions(self, text):
        """Commands in $(...) and `...` of an unquoted here-document line; the rest of the line is data."""
        k = 0
        while k < len(text):
            if text[k] == "\\":
                k += 2
            elif text.startswith("$((", k):
                close = _find_close(text, k + 2)
                if close < 0:
                    raise ValueError("unterminated arithmetic expansion in here-document")
                k = close + 1
            elif text.startswith("$(", k):
                close = _find_close(text, k + 2)
                if close < 0:
                    raise ValueError("unterminated command substitution in here-document")
                self._nested(text[k + 2:close])
                k = close + 1
            elif text[k] == "`":
                close = _find_backtick(text, k + 1)
                if close < 0:
                    raise ValueError("unterminated backtick in here-document")
                self._nested(text[k + 1:close].replace("\\`", "`"))
                k = close + 1
            else:
                k += 1
