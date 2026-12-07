# Python type hints

- Annotate parameters and return values in `apps/` for new functions and methods and for those whose implementation or signature you change. Leave `self`, `cls`, and obvious local types implicit. Keep unrelated legacy code untouched.
- Check callers and all return paths. Preserve runtime behavior and accepted inputs. Use `T | None` for nullable values and consider `TypedDict` for shared records with fixed keys.
- Follow Django and DRF contracts. Avoid speculative annotations, casts, or suppressions just to pass Pyright. Check the generated OpenAPI schema when serializer annotations affect it.
- CI checks new Python files under `apps/` in full and compares Pyright errors in modified files against the PR base. No file list is needed. Add missing check dependencies to `requirements/typecheck.txt` when needed.
- Stage new files, then run `uv run --no-project --python 3.14 --with-requirements requirements/typecheck.txt python utils/check_python_types.py "$(git merge-base origin/dev HEAD)"` from the repository root.
