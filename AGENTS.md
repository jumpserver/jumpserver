# Python type hints

- Annotate parameters and return values for new functions and methods and for those whose implementation or signature you change. Leave `self`, `cls`, and obvious local types implicit. Keep unrelated legacy code untouched.
- Check callers and all return paths. Preserve runtime behavior and accepted inputs. Use `T | None` for nullable values and consider `TypedDict` for shared records with fixed keys.
- Follow Django and DRF contracts. Avoid speculative annotations, casts, or suppressions just to pass Pyright. Check the generated OpenAPI schema when serializer annotations affect it.
- Pyright checks only the files listed in `[tool.pyright].include` in `pyproject.toml`. Add new modules and expand coverage as existing modules pass. Add any required check-only dependencies to `requirements/typecheck.txt`.
- Run the CI check locally with `uv run --no-project --python 3.14 --with-requirements requirements/typecheck.txt python -m pyright`.
