# Python type annotations

- Annotate parameters and return values on new or modified public service functions, shared helpers, Model methods, and custom ViewSet methods. Use `T | None` for optional values and `TypedDict` for fixed dictionary structures passed across modules.
- Check existing callers and every return branch before adding annotations. Preserve accepted inputs and runtime behavior. Leave `self`, `cls`, and inferable local variables implicit.
- Follow Django and DRF's actual interfaces. When annotating a serializer method used for schema generation, check the resulting OpenAPI schema.
- Expand the Pyright scope in `pyproject.toml` as modules are annotated and pass the check.
- Use `uv run --no-project --python 3.14 --with-requirements requirements/typecheck.txt python -m pyright` to run the CI type check locally.
