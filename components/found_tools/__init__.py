"""Find and read cached definitions of deferred tools without loading their servers.

Discovery leaves the schemas sent with each request stable for prompt caching.
Calls by name use the deferred tool's own validation, permission and logging.
"""
