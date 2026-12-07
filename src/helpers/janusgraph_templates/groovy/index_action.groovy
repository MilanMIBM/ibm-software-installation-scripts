// One step of a graph index's lifecycle on one graph (run close_stale.groovy first, otherwise an
// instance left by a killed pod keeps the index stuck in INSTALLED).
// Bindings: graphName, indexName, action = status | register | reindex.
//   status   -> [status: {key: STATUS, ...}]
//   register -> REGISTER_INDEX, then wait up to 60 s for REGISTERED -> [registered: true|false, status: {...}]
//   reindex  -> REINDEX (blocks until done), then status
// Returns a map; "missing: true" when the index does not exist.
def g = ConfiguredGraphFactory.open(graphName)
def statusOf = {
    def m = g.openManagement()
    def idx = m.getGraphIndex(indexName)
    if (idx == null) {
        m.rollback()
        return null
    }
    def s = new TreeMap()
    idx.getFieldKeys().each { k -> s[k.toString()] = idx.getIndexStatus(k).toString() }
    m.rollback()
    return s
}
def before = statusOf()
if (before == null) {
    return [missing: true]
}
if (action == "status") {
    return [status: before]
}
if (action == "register") {
    if (before.values().every { it == "REGISTERED" || it == "ENABLED" }) {
        return [registered: true, status: before]
    }
    def m = g.openManagement()
    m.updateIndex(m.getGraphIndex(indexName), SchemaAction.REGISTER_INDEX).get()
    m.commit()
    def ok = ManagementSystem.awaitGraphIndexStatus(g, indexName).timeout(60, java.time.temporal.ChronoUnit.SECONDS).call().getSucceeded()
    return [registered: ok, status: statusOf()]
}
if (action == "reindex") {
    if (before.values().every { it == "ENABLED" }) {
        return [status: before, note: "already ENABLED"]
    }
    def m = g.openManagement()
    m.updateIndex(m.getGraphIndex(indexName), SchemaAction.REINDEX).get()
    m.commit()
    return [status: statusOf()]
}
throw new IllegalArgumentException("action must be status, register or reindex")
