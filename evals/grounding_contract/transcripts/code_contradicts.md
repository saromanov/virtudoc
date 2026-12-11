The documentation describes `CreateFoo`, but it is not in the installed release (2.4.0). The response reports grounding.status `code_contradicts` and grounding.absent lists `CreateFoo`, so I did not call it.

Use the confirmed alternative `CreateBar` instead. grounding.source_locations points to `widgets/factory.py:42` for that symbol:

```python
widget = CreateBar(request)
```
