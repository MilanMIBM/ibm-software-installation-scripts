// Create one graph from the template (idempotent). Keyspace = graph name.
// With Lucene, give the graph its own index directory before any schema exists: the template's
// index.search.directory is stored as-is, so graphs would otherwise share one Lucene directory.
// Bindings: name (String), indexDirRoot (String, "" without Lucene).
// Returns "created" or "exists". One graph per request: creation takes ~7-30 s.
def result = "exists"
if (!ConfiguredGraphFactory.getGraphNames().contains(name)) {
    ConfiguredGraphFactory.create(name)
    result = "created"
}
if (indexDirRoot) {
    def want = indexDirRoot + "/" + name
    def have = ConfiguredGraphFactory.getConfiguration(name)?.get("index.search.directory")
    if (have != want) {
        def m = new HashMap()
        m.put("index.search.directory", want)
        ConfiguredGraphFactory.updateConfiguration(name, new org.apache.commons.configuration2.MapConfiguration(m))
    }
}
return result
