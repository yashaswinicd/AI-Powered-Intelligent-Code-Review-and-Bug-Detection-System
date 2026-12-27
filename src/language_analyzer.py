"""
Multi-language bug detector built on Tree-sitter.

Supports: Java, JavaScript, C, C++
Checks:   syntax errors, division by zero, hardcoded passwords, empty catch
          blocks, unused imports, resource leaks, null pointer risk, raw types,
          unused variables, magic numbers, SQL injection patterns, weak
          exception handling, infinite loops

These are heuristic checks on a single file. They do not follow types or data
flow across functions or files.

Needs: pip install tree-sitter tree-sitter-java tree-sitter-javascript
                   tree-sitter-c tree-sitter-cpp
Written for the tree-sitter 0.22+ Python API.

The result has the same shape as BugDetector.detect():
    {"total_bugs": int, "bugs": [ {type, line, column, severity,
                                   message, root_cause, suggestion}, ... ]}
"""

import importlib
import os
import re

try:
    from tree_sitter import Language, Parser
    TREE_SITTER_OK = True
except Exception:  # package missing or incompatible
    Language = Parser = None
    TREE_SITTER_OK = False


# extension -> (display name, python package that holds the grammar)
LANGUAGES = {
    ".java": ("Java", "tree_sitter_java"),
    ".js": ("JavaScript", "tree_sitter_javascript"),
    ".c": ("C", "tree_sitter_c"),
    ".h": ("C", "tree_sitter_c"),
    ".cpp": ("C++", "tree_sitter_cpp"),
    ".cc": ("C++", "tree_sitter_cpp"),
    ".cxx": ("C++", "tree_sitter_cpp"),
    ".hpp": ("C++", "tree_sitter_cpp"),
}

COMMENT_TYPES = {"comment", "line_comment", "block_comment"}
STRING_TYPES = {
    "string_literal", "string", "raw_string_literal", "concatenated_string",
}
DECLARATION_TYPES = {
    "variable_declarator", "init_declarator",
    "assignment_expression", "augmented_assignment_expression",
}
DIVISION_OPERATORS = {"/", "%", "/=", "%="}
ZERO_LITERAL = re.compile(r"^[+]?0+(\.0*)?[fFdDlLuU]*$")
SECRET_NAME = re.compile(
    r"(password|passwd|pwd|secret|api_?key|token)", re.IGNORECASE
)

DIVISION_CAUSE = {
    "Java": "Integer division by zero throws ArithmeticException at runtime.",
    "JavaScript": (
        "JavaScript does not crash on division by zero. It returns "
        "Infinity or NaN, which usually breaks the logic later."
    ),
    "C": "Division by zero is undefined behavior and usually crashes the program.",
    "C++": "Division by zero is undefined behavior and usually crashes the program.",
}

FUNCTION_TYPES = {
    "method_declaration", "constructor_declaration", "lambda_expression",
    "function_declaration", "function_expression", "arrow_function",
    "method_definition", "generator_function_declaration",
    "generator_function", "function_definition",
}
LOOP_TYPES = {
    "while_statement", "for_statement", "do_statement",
    "enhanced_for_statement", "for_in_statement", "for_range_loop",
}
IDENTIFIER_TYPES = {
    "identifier", "type_identifier", "shorthand_property_identifier",
    "namespace_identifier",
}

NUMBER_TYPES = {
    "number", "number_literal", "decimal_integer_literal",
    "hex_integer_literal", "octal_integer_literal", "binary_integer_literal",
    "decimal_floating_point_literal", "hex_floating_point_literal",
}
ORDINARY_NUMBERS = {0.0, 1.0, 2.0}

RAW_GENERIC_TYPES = {
    "List", "ArrayList", "LinkedList", "Map", "HashMap", "LinkedHashMap",
    "TreeMap", "ConcurrentHashMap", "Set", "HashSet", "LinkedHashSet",
    "TreeSet", "Queue", "Deque", "ArrayDeque", "PriorityQueue", "Vector",
    "Stack", "Collection", "Iterator", "Optional", "Comparator", "Comparable",
}

JAVA_RESOURCES = {
    "Scanner", "FileInputStream", "FileOutputStream", "FileReader",
    "FileWriter", "BufferedReader", "BufferedWriter", "InputStreamReader",
    "OutputStreamWriter", "PrintWriter", "RandomAccessFile", "Socket",
    "ServerSocket",
}
# function that opens -> function that closes
C_RESOURCES = {
    "fopen": "fclose", "malloc": "free", "calloc": "free", "open": "close",
}
ALLOCATORS = {"malloc", "calloc", "realloc", "fopen"}

SQL_PATTERN = re.compile(
    r"(\bselect\b[\s\S]+\bfrom\b|\binsert\s+into\b|\bupdate\s+\w+\s+set\b|"
    r"\bdelete\s+from\b|\bwhere\s+[\w.]+\s*(=|<|>|like\b|in\b))",
    re.IGNORECASE,
)
CONSTANT_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


class LanguageAnalyzer:

    def __init__(self):
        self._parsers = {}
        self._warned = set()

    # ---------------------------------------------------------
    # PUBLIC HELPERS
    # ---------------------------------------------------------

    @staticmethod
    def supports(filename):
        ext = os.path.splitext(filename or "")[1].lower()
        return ext in LANGUAGES

    def _get_parser(self, ext):
        name, package = LANGUAGES[ext]

        if package in self._parsers:
            return self._parsers[package]

        parser = None

        if TREE_SITTER_OK:
            try:
                module = importlib.import_module(package)
                language = Language(module.language())
                try:
                    parser = Parser(language)
                except TypeError:  # very old API
                    parser = Parser()
                    parser.set_language(language)
            except Exception as error:
                if package not in self._warned:
                    print(f"Tree-sitter grammar '{package}' not usable: {error}")
                    self._warned.add(package)

        self._parsers[package] = parser
        return parser

    # ---------------------------------------------------------
    # TREE UTILITIES
    # ---------------------------------------------------------

    @staticmethod
    def _walk(root):
        """Iterate over every node, left to right, without recursion."""
        stack = [root]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(reversed(node.children))

    @staticmethod
    def _text(source, node):
        return source[node.start_byte:node.end_byte].decode("utf-8", "replace")

    @staticmethod
    def _issue(kind, node, severity, message, cause, suggestion):
        row, column = node.start_point
        return {
            "type": kind,
            "line": row + 1,
            "column": column + 1,
            "severity": severity,
            "message": message,
            "root_cause": cause,
            "suggestion": suggestion,
        }

    @staticmethod
    def _ancestor(node, types):
        """Nearest ancestor whose type is in `types`, or None."""
        node = node.parent
        while node is not None and node.type not in types:
            node = node.parent
        return node

    def _scope(self, node, root):
        return self._ancestor(node, FUNCTION_TYPES) or root

    def _operator(self, source, node):
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is None or right is None:
            return ""
        return source[left.end_byte:right.start_byte].decode(
            "utf-8", "replace"
        ).strip()

    @staticmethod
    def _declared_name(node):
        """Identifier introduced by a declarator, looking through * and []."""
        name = node.child_by_field_name("name")
        if name is None:
            name = node.child_by_field_name("declarator")
        while name is not None and name.type != "identifier":
            inner = name.child_by_field_name("declarator")
            if inner is None:
                inner = next(
                    (c for c in name.named_children
                     if c.type.endswith("declarator") or c.type == "identifier"),
                    None,
                )
            name = inner
        return name

    def _call_name(self, source, node):
        """Function name for a call, looking through casts and parentheses."""
        while node is not None and node.type in (
            "cast_expression", "parenthesized_expression"
        ):
            node = (node.child_by_field_name("value")
                    or next(iter(node.named_children), None))
        if node is None or node.type != "call_expression":
            return ""
        function = node.child_by_field_name("function")
        return self._text(source, function) if function is not None else ""

    # ---------------------------------------------------------
    # CHECKS
    # ---------------------------------------------------------

    def _syntax_errors(self, root, language):
        errors = []
        stack = [root]

        while stack and len(errors) < 5:
            node = stack.pop()
            if not node.has_error:
                continue
            if node.type == "ERROR" or node.is_missing:
                if node.is_missing:
                    message = f"Missing '{node.type}'."
                else:
                    message = "Unexpected code that does not match the grammar."
                errors.append(self._issue(
                    "Syntax Error", node, "critical", message,
                    f"Invalid {language} syntax.",
                    "Fix the syntax error at the reported line.",
                ))
                continue
            stack.extend(reversed(node.children))

        return errors

    def _division_by_zero(self, root, source, language):
        issues = []
        severity = "medium" if language == "JavaScript" else "high"

        for node in self._walk(root):
            if node.type not in (
                "binary_expression", "assignment_expression",
                "augmented_assignment_expression",
            ):
                continue

            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is None or right is None:
                continue

            operator = source[left.end_byte:right.start_byte].decode(
                "utf-8", "replace"
            ).strip()

            if operator not in DIVISION_OPERATORS:
                continue

            if ZERO_LITERAL.match(self._text(source, right).strip()):
                issues.append(self._issue(
                    "Division By Zero", node, severity,
                    "Division or modulo by zero.",
                    DIVISION_CAUSE.get(language, "Division by zero."),
                    "Check that the divisor is not zero before dividing.",
                ))

        return issues

    def _hardcoded_passwords(self, root, source):
        issues = []

        for node in self._walk(root):
            if node.type not in DECLARATION_TYPES:
                continue

            name_node = (
                node.child_by_field_name("name")
                or node.child_by_field_name("declarator")
                or node.child_by_field_name("left")
            )
            value_node = (
                node.child_by_field_name("value")
                or node.child_by_field_name("right")
            )

            if name_node is None or value_node is None:
                continue
            if value_node.type not in STRING_TYPES:
                continue

            name = self._text(source, name_node)
            value = self._text(source, value_node).strip()

            if len(value) <= 2:  # empty string
                continue
            if not SECRET_NAME.search(name):
                continue

            issues.append(self._issue(
                "Hardcoded Password", node, "high",
                "A password, key or token is written directly in the code.",
                "Secrets in source code leak through version control.",
                "Read it from an environment variable or a config file "
                "that is not committed.",
            ))

        return issues

    def _empty_catch(self, root):
        issues = []

        for node in self._walk(root):
            if node.type != "catch_clause":
                continue

            body = node.child_by_field_name("body")
            if body is None:
                for child in node.children:
                    if child.type in (
                        "block", "statement_block", "compound_statement"
                    ):
                        body = child
                        break
            if body is None:
                continue

            has_statement = any(
                child.is_named and child.type not in COMMENT_TYPES
                for child in body.children
            )

            if not has_statement:
                issues.append(self._issue(
                    "Empty Except", node, "medium",
                    "Empty catch block silently ignores the error.",
                    "Swallowed errors hide real problems and make "
                    "debugging hard.",
                    "Log the error or handle it properly.",
                ))

        return issues

    # ---------------- unused imports and variables ----------------

    def _imported_names(self, root, source):
        """Yield (name, node) for every name brought in by an import."""
        for node in self._walk(root):
            if node.type == "import_declaration":  # Java
                if any(c.type == "asterisk" for c in node.children):
                    continue
                for child in node.named_children:
                    if child.type in ("scoped_identifier", "identifier"):
                        yield self._text(source, child).split(".")[-1], node

            elif node.type == "import_clause":  # JavaScript
                for item in self._walk(node):
                    if item.type == "import_specifier":
                        local = (item.child_by_field_name("alias")
                                 or item.child_by_field_name("name"))
                        yield self._text(source, local), item
                    elif (item.type == "identifier"
                          and item.parent.type != "import_specifier"):
                        yield self._text(source, item), item

            elif node.type == "variable_declarator":  # const x = require()
                name = node.child_by_field_name("name")
                value = node.child_by_field_name("value")
                if (name is not None and name.type == "identifier"
                        and self._call_name(source, value) == "require"):
                    yield self._text(source, name), node

            elif node.type == "using_declaration":  # C++ using std::cout;
                text = self._text(source, node)
                if "namespace" not in text and "::" in text:
                    yield text.rstrip("; ").split("::")[-1], node

    def _unused_imports(self, root, source):
        imports = list(self._imported_names(root, source))
        if not imports:
            return []

        used = set()
        has_jsx = False
        for node in self._walk(root):
            if node.type.startswith("jsx_"):
                has_jsx = True
            if node.type not in IDENTIFIER_TYPES:
                continue
            if self._ancestor(node, {
                "import_declaration", "import_statement", "using_declaration",
            }):
                continue
            parent = node.parent
            if (parent.type == "variable_declarator"
                    and parent.child_by_field_name("name") == node):
                continue
            used.add(self._text(source, node))

        if has_jsx:
            used.add("React")

        return [
            self._issue(
                "Unused Import", node, "low",
                f"'{name}' is imported but never used.",
                "Unused imports add clutter and hide real dependencies.",
                "Remove the import.",
            )
            for name, node in imports if name not in used
        ]

    def _unused_variables(self, root, source, language):
        issues = []
        # (scope start, scope end) -> names that are read inside that scope
        cache = {}

        def reads(scope):
            key = (scope.start_byte, scope.end_byte)
            if key not in cache:
                names = set()
                for node in self._walk(scope):
                    if node.type not in IDENTIFIER_TYPES:
                        continue
                    parent = node.parent
                    if (parent.type.endswith("declarator")
                            and self._declared_name(parent) == node):
                        continue
                    # "x = 5" writes x but does not use it
                    if (parent.type == "assignment_expression"
                            and parent.child_by_field_name("left") == node
                            and self._operator(source, parent) == "="):
                        continue
                    names.add(self._text(source, node))
                cache[key] = names
            return cache[key]

        for node in self._walk(root):
            if node.type in (
                "local_variable_declaration", "lexical_declaration",
                "variable_declaration",
            ):
                declaration = node
                declarators = [c for c in node.named_children
                               if c.type == "variable_declarator"]
            elif node.type == "declaration" and language in ("C", "C++"):
                # globals may be used from other files, so locals only
                if self._ancestor(node, FUNCTION_TYPES) is None:
                    continue
                declaration = node
                declarators = node.children_by_field_name("declarator")
            else:
                continue

            if declaration.parent.type == "export_statement":
                continue

            for declarator in declarators:
                if declarator.type == "function_declarator":
                    continue
                value = declarator.child_by_field_name("value")
                if self._call_name(source, value) == "require":
                    continue  # reported as Unused Import
                if language == "C++" and value is not None and value.type in (
                    "argument_list", "initializer_list"
                ):
                    kind = declaration.child_by_field_name("type")
                    if kind is not None and kind.type != "primitive_type":
                        continue  # likely an RAII object such as a lock

                if declarator.type == "identifier":
                    name_node = declarator
                else:
                    name_node = declarator.child_by_field_name("name")
                    if name_node is None:
                        name_node = self._declared_name(declarator)
                if name_node is None or name_node.type != "identifier":
                    continue  # destructuring and similar

                name = self._text(source, name_node)
                scope = self._scope(node, root)
                if declarator.type == "identifier":
                    # "int x;" puts the name directly under the declaration
                    used = any(
                        n.type == "identifier" and n != name_node
                        and self._text(source, n) == name
                        and not (
                            n.parent.type == "assignment_expression"
                            and n.parent.child_by_field_name("left") == n
                        )
                        for n in self._walk(scope)
                    )
                else:
                    used = name in reads(scope)

                if not used:
                    issues.append(self._issue(
                        "Unused Variable", name_node, "low",
                        f"Variable '{name}' is never used.",
                        "Dead variables suggest leftover or unfinished code.",
                        "Remove it or use it.",
                    ))

        return issues

    # ---------------- resources and null safety ----------------

    def _resource_leaks(self, root, source, language):
        issues = []

        for node in self._walk(root):
            if node.type not in (
                "variable_declarator", "init_declarator",
                "assignment_expression",
            ):
                continue

            value = (node.child_by_field_name("value")
                     or node.child_by_field_name("right"))
            if node.type == "assignment_expression":
                target = node.child_by_field_name("left")
            else:
                target = self._declared_name(node)
            if value is None or target is None or target.type != "identifier":
                continue  # fields are usually closed elsewhere

            closer = None
            if language == "Java":
                if value.type == "object_creation_expression":
                    kind = value.child_by_field_name("type")
                    if self._text(source, kind) in JAVA_RESOURCES:
                        closer = "close"
            elif language in ("C", "C++"):
                closer = C_RESOURCES.get(self._call_name(source, value))
                if language == "C++" and value.type == "new_expression":
                    closer = "delete"
            elif self._call_name(source, value) == "fs.openSync":
                closer = "closeSync"
            if closer is None:
                continue

            # try-with-resources closes automatically
            if self._ancestor(node, {"resource_specification"}):
                continue

            name = re.escape(self._text(source, target))
            scope_text = self._text(source, self._scope(node, root))
            released = [
                rf"\b{name}\s*\.\s*close\s*\(",
                rf"\b(fclose|free|close|closeSync)\s*\(\s*{name}\b",
                rf"\bdelete\s*(\[\s*\])?\s*{name}\b",
                rf"\breturn\s+{name}\s*;",             # caller owns it
                rf"\btry\s*\(\s*{name}\s*[;)]",        # Java 9 style
                rf"(\.|->)\s*\w+\s*=\s*{name}\s*;",    # stored in a field
                rf"\bthis\.\w+\s*=\s*{name}\b",
            ]
            if any(re.search(p, scope_text) for p in released):
                continue

            issues.append(self._issue(
                "Resource Leak", node, "high",
                f"'{self._text(source, target)}' is opened but never released.",
                "Unreleased files, streams or memory build up over time.",
                "Use try-with-resources." if language == "Java"
                else f"Call {closer} on every exit path.",
            ))

        return issues

    def _null_pointer_risk(self, root, source):
        issues = []

        for node in self._walk(root):
            if node.type not in (
                "variable_declarator", "init_declarator",
                "assignment_expression",
            ):
                continue

            value = (node.child_by_field_name("value")
                     or node.child_by_field_name("right"))
            if node.type == "assignment_expression":
                target = node.child_by_field_name("left")
            else:
                target = self._declared_name(node)
            if value is None or target is None or target.type != "identifier":
                continue

            is_null = self._text(source, value) in (
                "null", "NULL", "nullptr", "undefined"
            )
            if not is_null and self._call_name(source, value) not in ALLOCATORS:
                continue

            name = self._text(source, target)
            scope = self._scope(node, root)

            for use in self._walk(scope):
                if use.start_byte < node.end_byte:
                    continue
                if use.type != "identifier" or self._text(source, use) != name:
                    continue

                parent = use.parent
                # reassigned or address passed on: no longer known to be null
                if (parent.type == "assignment_expression"
                        and parent.child_by_field_name("left") == use):
                    break
                if (parent.type in ("unary_expression", "pointer_expression")
                        and self._text(source, parent).startswith("&")):
                    break
                # tested before use: assume it is guarded
                if self._is_guard(source, use):
                    break

                first = parent.children[0] if parent.children else None
                dereferenced = (
                    (parent.type in (
                        "field_access", "member_expression",
                        "field_expression", "subscript_expression",
                        "array_access",
                    ) and first == use
                     and "?." not in self._text(source, parent))
                    or (parent.type == "method_invocation"
                        and parent.child_by_field_name("object") == use)
                    or (parent.type == "pointer_expression"
                        and self._text(source, parent).startswith("*"))
                )
                if dereferenced:
                    issues.append(self._issue(
                        "Null Pointer Risk", use, "high",
                        f"'{name}' may be null when it is used here.",
                        "It was set to null, or came from a call that can "
                        "return null, and is not checked.",
                        "Check for null before using it.",
                    ))
                    break

        return issues

    def _is_guard(self, source, use):
        node = use
        while node.parent is not None and node.parent.type not in FUNCTION_TYPES:
            parent = node.parent
            if parent.type in (
                "if_statement", "while_statement", "ternary_expression",
                "conditional_expression", "for_statement",
            ) and parent.child_by_field_name("condition") == node:
                return True
            if parent.type == "binary_expression" and self._operator(
                source, parent
            ) in ("==", "!=", "===", "!==", "&&", "||"):
                return True
            if parent.type == "unary_expression" and self._text(
                source, parent
            ).startswith("!"):
                return True
            node = parent
        return False

    # ---------------- types and literals ----------------

    def _raw_types(self, root, source):
        issues = []
        own_classes = {
            self._text(source, n.child_by_field_name("name"))
            for n in self._walk(root)
            if n.type in ("class_declaration", "interface_declaration")
        }

        for node in self._walk(root):
            if node.type != "type_identifier":
                continue
            name = self._text(source, node)
            if name not in RAW_GENERIC_TYPES or name in own_classes:
                continue
            if node.parent.type in (
                "generic_type", "class_literal", "instanceof_expression",
                "scoped_type_identifier",
            ):
                continue
            issues.append(self._issue(
                "Raw Type", node, "medium",
                f"Raw use of generic type '{name}'.",
                "Raw types switch off compile-time type checking.",
                f"Add a type argument, for example {name}<...>.",
            ))

        return issues

    def _magic_numbers(self, root, source):
        issues = []

        for node in self._walk(root):
            if node.type not in NUMBER_TYPES:
                continue

            text = self._text(source, node).replace("_", "")
            try:
                if text.lower().startswith(("0x", "0b")):
                    number = int(text.rstrip("uUlLn"), 0)
                else:
                    number = float(text.rstrip("fFdDlLuUn"))
            except ValueError:
                number = None
            if number in ORDINARY_NUMBERS:
                continue

            parent = node.parent
            if parent.type == "unary_expression":
                parent = parent.parent
            # a number assigned straight to a variable already has a name
            if parent.type in (
                "variable_declarator", "init_declarator", "enumerator",
                "preproc_def", "array_declarator", "field_declaration",
            ):
                continue
            if self._is_constant_context(source, node):
                continue

            issues.append(self._issue(
                "Magic Number", node, "low",
                f"Unexplained number {self._text(source, node)}.",
                "Readers cannot tell what the value means.",
                "Move it into a named constant.",
            ))

        return issues

    def _is_constant_context(self, source, node):
        node = node.parent
        while node is not None and node.type not in FUNCTION_TYPES:
            if node.type in (
                "annotation", "enum_declaration", "enumerator_list",
                "preproc_def",
            ):
                return True
            if node.type in (
                "local_variable_declaration", "field_declaration",
                "lexical_declaration", "declaration",
            ):
                head = self._text(source, node).split("=")[0]
                return bool(re.search(r"\b(final|const|constexpr)\b", head))
            node = node.parent
        return False

    # ---------------- SQL injection ----------------

    def _sql_injection(self, root, source):
        issues = []

        def is_plus(n):
            return (n.type == "binary_expression"
                    and self._operator(source, n) == "+")

        def parts(n):
            stack = [n]
            while stack:
                item = stack.pop()
                if is_plus(item) or item.type == "parenthesized_expression":
                    stack.extend(reversed(item.named_children))
                else:
                    yield item

        def is_variable(n):
            if n.type in STRING_TYPES or n.type in NUMBER_TYPES:
                return False
            return not CONSTANT_NAME.match(self._text(source, n))

        def has_sql(items):
            text = " ".join(
                self._text(source, i).strip("\"'`")
                for i in items if i.type in STRING_TYPES
            )
            return bool(SQL_PATTERN.search(text))

        for node in self._walk(root):
            unsafe = False

            if is_plus(node) and not is_plus(node.parent):
                items = list(parts(node))
                unsafe = has_sql(items) and any(map(is_variable, items))

            elif (node.type in (
                    "assignment_expression", "augmented_assignment_expression")
                  and self._operator(source, node) == "+="):
                items = list(parts(node.child_by_field_name("right")))
                unsafe = has_sql(items) and any(map(is_variable, items))

            elif node.type == "template_string":
                unsafe = (
                    any(c.type == "template_substitution"
                        for c in node.children)
                    and bool(SQL_PATTERN.search(self._text(source, node)))
                )

            elif node.type in ("call_expression", "method_invocation"):
                function = (node.child_by_field_name("function")
                            or node.child_by_field_name("name"))
                arguments = node.child_by_field_name("arguments")
                if (function is not None and arguments is not None
                        and self._text(source, function).split(".")[-1]
                        in ("format", "sprintf", "snprintf", "formatted")):
                    unsafe = any(
                        a.type in STRING_TYPES
                        and "%s" in self._text(source, a)
                        and SQL_PATTERN.search(self._text(source, a))
                        for a in arguments.named_children
                    )

            if unsafe:
                issues.append(self._issue(
                    "SQL Injection", node, "critical",
                    "SQL query is built by inserting values into a string.",
                    "Input placed in the query text can change what the "
                    "query does.",
                    "Use prepared statements or parameterized queries.",
                ))

        return issues

    # ---------------- exceptions and loops ----------------

    def _weak_exception_handling(self, root, source, language):
        issues = []

        for node in self._walk(root):
            if node.type != "catch_clause":
                continue
            body = node.child_by_field_name("body")
            if body is None:
                continue

            statements = [c for c in body.named_children
                          if c.type not in COMMENT_TYPES]
            if not statements:
                continue  # already reported as Empty Except

            rethrows = any(n.type == "throw_statement"
                           for n in self._walk(body))
            header = source[node.start_byte:body.start_byte].decode(
                "utf-8", "replace"
            )
            texts = [self._text(source, s) for s in statements]
            message = None

            if language == "Java":
                if (not rethrows
                        and re.search(r"\b(Exception|Throwable)\b", header)):
                    message = "Catching a very broad exception type."
                elif all(".printStackTrace()" in t for t in texts):
                    message = "Exception is only printed, not handled."
            elif language == "C++":
                if "..." in header and not rethrows:
                    message = "catch (...) hides what actually failed."
            elif language == "JavaScript":
                if all(t.startswith("console.log(") for t in texts):
                    message = "Error is only logged with console.log."

            if message:
                issues.append(self._issue(
                    "Weak Exception Handling", node, "medium", message,
                    "Unrelated failures get treated the same way or ignored.",
                    "Catch specific errors and recover, or rethrow.",
                ))

        return issues

    def _has_exit(self, source, loop, body):
        for node in self._walk(body):
            if node.type in (
                "return_statement", "throw_statement", "goto_statement",
                "break_statement", "yield_statement", "yield_expression",
            ):
                # ignore exits that belong to a nested function
                owner = self._ancestor(node, FUNCTION_TYPES)
                if owner is not None and owner.start_byte >= loop.start_byte:
                    continue
                if node.type != "break_statement" or node.named_child_count:
                    return True  # labeled breaks count as leaving
                target = self._ancestor(
                    node,
                    LOOP_TYPES | {"switch_statement", "switch_expression"},
                )
                if target == loop:
                    return True
            elif node.type in ("call_expression", "method_invocation"):
                if re.match(r"(std::)?(exit|_exit|abort|System\.exit|"
                            r"process\.exit)\s*\(", self._text(source, node)):
                    return True
        return False

    def _condition_never_changes(self, source, loop, condition, scope):
        """True if a comparison uses only locals the loop never modifies."""
        while condition.type == "parenthesized_expression":
            condition = condition.named_children[0]
        if (condition.type != "binary_expression"
                or self._operator(source, condition)
                not in ("<", ">", "<=", ">=", "!=", "!==")):
            return False

        sides = [condition.child_by_field_name("left"),
                 condition.child_by_field_name("right")]
        if any(s.type != "identifier" and s.type not in NUMBER_TYPES
               for s in sides):
            return False
        names = {self._text(source, s) for s in sides if s.type == "identifier"}
        if not names:
            return False

        local = {
            self._text(source, name)
            for n in self._walk(scope)
            if n.type in ("variable_declarator", "init_declarator")
            for name in [self._declared_name(n)] if name is not None
        }
        if not names <= local:
            return False  # parameters and fields may change elsewhere

        scope_text = self._text(source, scope)
        # closures declared in this scope can modify its locals
        if any(n != scope and n.type in FUNCTION_TYPES
               for n in self._walk(scope)):
            return False
        loop_text = self._text(source, loop)
        for name in map(re.escape, names):
            if re.search(rf"&\s*{name}\b", scope_text):
                return False  # could change through a pointer or reference
            if re.search(
                rf"(\+\+|--)\s*{name}\b|\b{name}\s*(\+\+|--)|"
                rf"\b{name}\s*([-+*/%&|^]|<<|>>)?=(?!=)|>>\s*{name}\b",
                loop_text[loop_text.find("("):],
            ):
                return False
            # C++ reference arguments can also modify it
            if re.search(rf"[(,]\s*{name}\s*[,)]", loop_text):
                return False
        return True

    def _infinite_loops(self, root, source):
        issues = []

        for node in self._walk(root):
            if node.type not in (
                "while_statement", "for_statement", "do_statement"
            ):
                continue
            body = node.child_by_field_name("body")
            if body is None or self._has_exit(source, node, body):
                continue

            condition = node.child_by_field_name("condition")
            text = ""
            if condition is not None:
                text = self._text(source, condition).strip("(); \t\n")

            if text in ("", "true", "1"):
                message = "Loop has no exit condition, break or return."
            elif self._condition_never_changes(
                source, node, condition, self._scope(node, root)
            ):
                message = "Loop condition never changes inside the loop."
            else:
                continue

            issues.append(self._issue(
                "Infinite Loop", node, "high", message,
                "The program can hang or use up CPU.",
                "Update the loop variable or add a reachable exit.",
            ))

        return issues

    # ---------------------------------------------------------
    # MAIN ENTRY
    # ---------------------------------------------------------

    def detect(self, code, filename):
        ext = os.path.splitext(filename or "")[1].lower()

        if ext not in LANGUAGES:
            return {"total_bugs": 0, "bugs": []}

        language = LANGUAGES[ext][0]
        parser = self._get_parser(ext)

        if parser is None:
            return {
                "total_bugs": 0,
                "bugs": [],
                "note": (
                    f"{language} analysis is unavailable. "
                    "Install the tree-sitter packages from requirements.txt."
                ),
            }

        if not isinstance(code, str):
            code = ""

        source = code.encode("utf-8")
        tree = parser.parse(source)
        root = tree.root_node

        # A broken tree gives unreliable results, so report syntax only.
        if root.has_error:
            bugs = self._syntax_errors(root, language)
        else:
            bugs = []
            bugs.extend(self._division_by_zero(root, source, language))
            bugs.extend(self._hardcoded_passwords(root, source))
            bugs.extend(self._empty_catch(root))
            bugs.extend(self._unused_imports(root, source))
            bugs.extend(self._unused_variables(root, source, language))
            bugs.extend(self._resource_leaks(root, source, language))
            bugs.extend(self._null_pointer_risk(root, source))
            if language == "Java":
                bugs.extend(self._raw_types(root, source))
            bugs.extend(self._magic_numbers(root, source))
            bugs.extend(self._sql_injection(root, source))
            bugs.extend(
                self._weak_exception_handling(root, source, language)
            )
            bugs.extend(self._infinite_loops(root, source))

        seen = set()
        unique = []
        for bug in sorted(bugs, key=lambda b: (b["line"], b["column"])):
            key = (bug["type"], bug["line"], bug["column"])
            if key not in seen:
                seen.add(key)
                unique.append(bug)

        return {"total_bugs": len(unique), "bugs": unique}


# ---------------------------------------------------------
# QUICK SELF TEST:  python -m src.language_analyzer
# ---------------------------------------------------------

SAMPLES = {
    "Main.java": """public class Main {
    public static void main(String[] args) {
        int x = 10 / 0;
        String password = "admin123";
        try {
            System.out.println(x);
        } catch (Exception e) {
        }
    }
}
""",
    "app.js": """const apiKey = "abc123";
let total = 5 / 0;
try {
  run();
} catch (err) {
}
""",
    "main.c": """#include <stdio.h>
int main() {
    char *password = "root";
    int y = 8 / 0;
    printf("%d", y);
    return 0;
}
""",
    "main.cpp": """#include <iostream>
int main() {
    int z = 4 % 0;
    try {
        std::cout << z;
    } catch (...) {
    }
    return 0;
}
""",
    "broken.java": """public class Broken {
    public static void main(String[] args) {
        int x = ;
    }
}
""",
    "Rules.java": """import java.util.*;
import java.io.File;
import java.util.Scanner;

public class Rules {
    void run(String id) {
        Scanner sc = new Scanner(System.in);
        List items = new ArrayList();
        String name = null;
        name.length();
        int unused = 5;
        String q = "SELECT * FROM users WHERE id=" + id;
        items.add(q + sc.nextLine() + 42);
        try {
            run(id);
        } catch (Exception e) {
            e.printStackTrace();
        }
        while (true) {
        }
    }
}
""",
}

if __name__ == "__main__":
    analyzer = LanguageAnalyzer()

    for name, sample in SAMPLES.items():
        result = analyzer.detect(sample, name)
        print(f"\n== {name}: {result['total_bugs']} issue(s)")
        if result.get("note"):
            print("  note:", result["note"])
        for bug in result["bugs"]:
            print(f"  line {bug['line']}: {bug['type']} [{bug['severity']}]")