"""Workspace license rules for SPDX 2.3 expressions."""

import re

# Token positions enforce SPDX's spacing rules for WITH and the + suffix.
_ID = r"[A-Za-z0-9.-]+"
_REF = rf"(?:DocumentRef-{_ID}:)?LicenseRef-{_ID}"
_TOKEN = re.compile(rf"{_REF}|{_ID}|[()+]")
_OPERATORS = {"AND", "OR", "WITH", "NONE", "NOASSERTION"}
_MISSING = {"", "NONE", "NOASSERTION"}


def parse_expression(text):
    """Return a syntax tree with case-normalized SPDX identifiers."""
    tokens = list(_TOKEN.finditer(text))
    end = 0
    for token in tokens:
        if text[end:token.start()].strip(" \t"):
            raise ValueError("invalid SPDX token")
        end = token.end()
    if text[end:].strip(" \t"):
        raise ValueError("invalid SPDX token")

    pos = 0

    def peek():
        return tokens[pos].group() if pos < len(tokens) else ""

    def take():
        nonlocal pos
        value = peek()
        pos += 1
        return value

    def take_binary_operator():
        left, operator = tokens[pos - 1:pos + 1]
        take()
        if left.end() == operator.start() and left.group() != ")":
            raise ValueError("SPDX operator needs whitespace or parentheses")
        if pos < len(tokens):
            right = tokens[pos]
            if operator.end() == right.start() and right.group() != "(":
                raise ValueError("SPDX operator needs whitespace or parentheses")

    def term():
        word = take()
        if word == "(":
            value = expression()
            if take() != ")":
                raise ValueError("unclosed SPDX parenthesis")
            return value
        if word in _OPERATORS or not re.fullmatch(rf"{_REF}|{_ID}", word):
            raise ValueError("expected an SPDX license identifier")
        reference = re.fullmatch(_REF, word) is not None
        # Document and license references are local names.
        name = word if reference else word.lower()
        if peek() == "+":
            if reference or tokens[pos - 1].end() != tokens[pos].start():
                raise ValueError("invalid SPDX + suffix")
            name += take()
        if peek() == "WITH":
            if tokens[pos - 1].end() == tokens[pos].start():
                raise ValueError("WITH requires surrounding whitespace")
            take()
            if pos == len(tokens) or tokens[pos - 1].end() == tokens[pos].start():
                raise ValueError("WITH requires surrounding whitespace")
            exception = take()
            if exception in _OPERATORS or not re.fullmatch(_ID, exception):
                raise ValueError("expected an SPDX exception identifier")
            name += " WITH " + exception.lower()
        return ("license", name)

    def conjunction():
        terms = [term()]
        while peek() == "AND":
            take_binary_operator()
            terms.append(term())
        return ("AND", *terms) if len(terms) > 1 else terms[0]

    def expression():
        terms = [conjunction()]
        while peek() == "OR":
            take_binary_operator()
            terms.append(conjunction())
        return ("OR", *terms) if len(terms) > 1 else terms[0]

    try:
        tree = expression()
    except RecursionError as error:
        raise ValueError("SPDX expression is nested too deeply") from error
    if peek():
        raise ValueError("unexpected token after SPDX expression")
    return tree


def license_issues(text, rules, exceptions):
    """Yield policy violations, retaining ambiguous choices for explicit review."""
    if text is None or text.strip() in _MISSING:
        yield "license_missing", "no SPDX license was declared", {}
        return
    try:
        tree = parse_expression(text)
    except ValueError:
        yield "license_ambiguous", "invalid SPDX expression", {"expression": text}
        return
    if tree in exceptions:
        return

    def classify(node):
        operator, *children = node
        if operator == "license":
            atom = children[0]
            rule = rules.get(atom)
            if rule is None:
                # WITH and + cannot silently remove a restriction on the base license.
                base = atom.split(" WITH ", 1)[0].removesuffix("+")
                rule = rules.get(base) if rules.get(base) in {"deny", "copyleft"} else None
            if rule == "allow":
                return set()
            if rule == "copyleft":
                return {("license_copyleft", atom)}
            if rule is None and re.match(_REF, atom):
                return {("license_ambiguous", atom)}
            return {("license_disallowed", atom)}
        branches = [classify(child) for child in children]
        issues = set().union(*branches)
        outcomes = [{code for code, _ in branch} for branch in branches]
        if operator == "OR" and any(outcome != outcomes[0] for outcome in outcomes[1:]):
            issues.add(("license_ambiguous", ""))
        return issues

    messages = {
        "license_copyleft": "SPDX license is restricted by the workspace copyleft policy",
        "license_disallowed": "SPDX license is outside the workspace allowlist",
        "license_ambiguous": "SPDX terms require an explicit workspace decision",
    }
    for code, atom in sorted(classify(tree)):
        details = {"expression": text}
        if atom:
            details["license"] = atom
        yield code, messages[code], details
