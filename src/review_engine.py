"""
Review engine: bug detection, style checks, quality score and ML prediction.

Python files are checked with BugDetector plus the AST review checks below.
All other files go to LanguageAnalyzer (Tree-sitter).

The ML model may be either:
  * a scikit-learn Pipeline, which takes raw source code, or
  * a plain estimator, which needs features from vectorizer.pkl.
"""

import ast
import logging
import sys
from pathlib import Path

import joblib
from sklearn.pipeline import Pipeline

# Project root directory
BASE_DIR = Path(__file__).resolve().parent.parent

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from config import settings
from src.bug_detector import BugDetector
from src.code_parser import CodeParser
from src.language_analyzer import LanguageAnalyzer

logger = logging.getLogger(__name__)


def resolve_project_path(path_value):
    """Resolve configured paths relative to the project root."""
    path = Path(path_value)

    if not path.is_absolute():
        path = BASE_DIR / path

    return path.resolve()


MODEL_PATH = resolve_project_path(settings.MODEL_PATH)
# settings.py may not define VECTORIZER_PATH, because a Pipeline needs none
VECTORIZER_PATH = resolve_project_path(
    getattr(settings, "VECTORIZER_PATH", "models/vectorizer.pkl")
)

BUG_LABELS = {"1", "true", "bug", "bug detected", "defective"}
CLEAN_LABELS = {
    "0", "false", "clean", "code looks clean", "no bug", "no bugs",
}

SEVERITY_ALIASES = {
    "critical": "critical",
    "high": "high",
    "medium": "medium",
    "moderate": "medium",
    "low": "low",
    "info": "low",
    "informational": "low",
}
SEVERITY_PENALTIES = {"critical": 40, "high": 20, "medium": 8, "low": 2}

# Block statements that add one level of nesting
NESTED_TYPES = (
    ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith,
)
MAX_NESTING_DEPTH = 4


class ReviewEngine:
    """Run every review check on one source file."""

    def __init__(self):
        self.bug_detector = BugDetector()
        self.code_parser = CodeParser()
        self.language_analyzer = LanguageAnalyzer()

        self.ml_model = None
        self.vectorizer = None
        self.ml_available = False

        self._load_ml_model()

    # ---------------------------------------------------------
    # ML MODEL
    # ---------------------------------------------------------

    def _load_ml_model(self):
        """Load the model, plus the vectorizer only if the model needs it."""
        if not MODEL_PATH.is_file():
            logger.warning("ML model file not found: %s", MODEL_PATH)
            return

        try:
            model = joblib.load(MODEL_PATH)

            if not callable(getattr(model, "predict", None)):
                raise TypeError("The loaded ML model has no predict() method.")

            vectorizer = None

            if not isinstance(model, Pipeline):
                if not VECTORIZER_PATH.is_file():
                    raise FileNotFoundError(
                        f"Vectorizer file not found: {VECTORIZER_PATH}"
                    )

                vectorizer = joblib.load(VECTORIZER_PATH)

                if not callable(getattr(vectorizer, "transform", None)):
                    raise TypeError(
                        "The loaded vectorizer has no transform() method."
                    )

        except Exception as exc:
            # The app must keep working with rule-based checks only
            logger.warning("ML model could not be loaded: %s", exc)
            return

        self.ml_model = model
        self.vectorizer = vectorizer
        self.ml_available = True
        logger.info("ML model loaded: %s", MODEL_PATH)

    def ml_predict(self, code):
        """Return the model prediction, or None if unavailable."""
        if not self.ml_available:
            return None

        try:
            if isinstance(self.ml_model, Pipeline):
                features = [code]
            else:
                features = self.vectorizer.transform([code])

            prediction = self.ml_model.predict(features)[0]

            confidence = None
            predict_proba = getattr(self.ml_model, "predict_proba", None)
            if callable(predict_proba):
                probabilities = predict_proba(features)[0]
                confidence = round(float(max(probabilities)) * 100, 2)

        except Exception:
            logger.exception("ML prediction failed")
            return None

        label = str(prediction).strip().lower()

        if label in BUG_LABELS:
            result, has_bug = "Bug Detected", True
        elif label in CLEAN_LABELS:
            result, has_bug = "Code Looks Clean", False
        else:
            # Do not guess when the model uses unknown labels
            result, has_bug = str(prediction), None

        return {
            "prediction": result,
            "confidence": confidence,
            "has_bug": has_bug,
        }

    # ---------------------------------------------------------
    # PYTHON REVIEW CHECKS
    # ---------------------------------------------------------

    @staticmethod
    def _parse(code):
        """Return the AST, or None when the code has a syntax error."""
        try:
            return ast.parse(code)
        except SyntaxError:
            return None

    @staticmethod
    def _review_issue(kind, line, severity, message, suggestion):
        return {
            "type": kind,
            "line": line,
            "severity": severity,
            "message": message,
            "suggestion": suggestion,
        }

    def check_naming_conventions(self, code):
        """Flag camelCase function and variable names."""
        tree = self._parse(code)
        if tree is None:
            return []

        issues = {}

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name, kind, tail = node.name, "function", node.name
            elif isinstance(node, ast.Name) and isinstance(
                node.ctx, ast.Store
            ):
                # A capital first letter alone is allowed for variables
                name, kind, tail = node.id, "variable", node.id[1:]
            else:
                continue

            if "_" in name or not any(char.isupper() for char in tail):
                continue

            message = f'Use snake_case instead of camelCase: "{name}"'
            # The key removes repeats of the same name on one line
            issues[(node.lineno, message)] = self._review_issue(
                "Naming Convention", node.lineno, "low", message,
                f"Python convention: use snake_case for {kind} names.",
            )

        return list(issues.values())

    def check_missing_docstrings(self, code):
        """Flag functions and classes without a docstring."""
        tree = self._parse(code)
        if tree is None:
            return []

        return [
            self._review_issue(
                "Missing Docstring", node.lineno, "low",
                f'"{node.name}" has no docstring.',
                "Add a docstring explaining its purpose.",
            )
            for node in ast.walk(tree)
            if isinstance(
                node,
                (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
            )
            and ast.get_docstring(node) is None
        ]

    def check_complexity(self, code):
        """Flag blocks nested more than MAX_NESTING_DEPTH levels."""
        tree = self._parse(code)
        if tree is None:
            return []

        issues = []

        def walk_body(statements, depth=0):
            for node in statements:
                current = depth

                if isinstance(node, NESTED_TYPES):
                    current += 1

                    if current > MAX_NESTING_DEPTH:
                        issues.append(self._review_issue(
                            "High Complexity", node.lineno, "medium",
                            f"Code is deeply nested (depth: {current}).",
                            "Refactor nested blocks into smaller functions.",
                        ))

                for field in ("body", "orelse", "finalbody"):
                    child = getattr(node, field, None)
                    if isinstance(child, list):
                        walk_body(child, current)

                for handler in getattr(node, "handlers", []):
                    walk_body(handler.body, current)

        walk_body(tree.body)
        return issues

    def check_unused_imports(self, code):
        """Flag imported names that are never read."""
        tree = self._parse(code)
        if tree is None:
            return []

        imports = []

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.asname or alias.name.split(".")[0]
                    imports.append((name, node.lineno))
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        imports.append(
                            (alias.asname or alias.name, node.lineno)
                        )

        loaded = {
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        }

        return [
            self._review_issue(
                "Unused Import", line, "low",
                f'Import "{name}" may be unused.',
                f"Remove the unused import: {name}.",
            )
            for name, line in imports
            if name not in loaded
        ]

    # ---------------------------------------------------------
    # SCORE AND GRADE
    # ---------------------------------------------------------

    @staticmethod
    def normalize_severity(issue):
        """Map any severity spelling to critical, high, medium or low."""
        severity = str(issue.get("severity", "low")).strip().lower()
        return SEVERITY_ALIASES.get(severity, "low")

    def calculate_score(self, all_issues):
        """Start at 100 and subtract a penalty for each issue."""
        penalty = sum(
            SEVERITY_PENALTIES[self.normalize_severity(issue)]
            for issue in all_issues
        )
        return max(0, min(100, 100 - penalty))

    @staticmethod
    def calculate_grade(score):
        """Turn a 0-100 score into a letter grade."""
        if score >= 90:
            return "A - Excellent"
        if score >= 75:
            return "B - Good"
        if score >= 60:
            return "C - Average"
        if score >= 40:
            return "D - Needs Work"
        return "F - Poor"

    # ---------------------------------------------------------
    # MAIN REVIEW
    # ---------------------------------------------------------

    def review(self, code, filename="code.py"):
        """Review one file and return the full report."""
        stats = self.code_parser.get_code_stats(code)
        is_python = filename.lower().endswith(".py")

        if is_python:
            bug_result = self.bug_detector.detect(code)
        else:
            bug_result = self.language_analyzer.detect(code, filename)

        review_issues = []

        if is_python:
            for check in (
                self.check_naming_conventions,
                self.check_missing_docstrings,
                self.check_complexity,
                self.check_unused_imports,
            ):
                review_issues.extend(check(code))

        all_issues = bug_result.get("bugs", []) + review_issues
        score = self.calculate_score(all_issues)

        return {
            "filename": filename,
            "stats": stats,
            "score": score,
            "grade": self.calculate_grade(score),
            "total_issues": len(all_issues),
            "bugs": bug_result,
            "review_issues": review_issues,
            "all_issues": all_issues,
            "ml_prediction": self.ml_predict(code),
        }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    engine = ReviewEngine()

    sample_code = """\
def divide(a, b):
    return a / 0

print(divide(10, 2))
"""

    result = engine.review(sample_code, "test.py")

    print(f"Review Score: {result['score']}/100")
    print(f"Grade: {result['grade']}")
    print(f"Total Issues: {result['total_issues']}")

    for issue in result["all_issues"]:
        print(
            f"{issue.get('severity', 'low')} | "
            f"{issue.get('type')} | "
            f"Line {issue.get('line')}"
        )

    print("ML available:", engine.ml_available)

    if result["ml_prediction"]:
        print("ML Prediction:", result["ml_prediction"]["prediction"])