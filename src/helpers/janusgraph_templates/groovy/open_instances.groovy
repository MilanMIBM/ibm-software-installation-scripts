// Read-only: open JanusGraph instances per graph, split into live (a running pod) and stale.
// Bindings: live (List of live pod names). Returns a map: graph -> [open: [...], stale: [...]].
def out = [:]
def names = new ArrayList(ConfiguredGraphFactory.getGraphNames())
names.add("ConfigurationManagementGraph")
names.each { n ->
    def g = (n == "ConfigurationManagementGraph") ? org.janusgraph.graphdb.management.JanusGraphManager.getInstance().getGraph(n) : ConfiguredGraphFactory.open(n)
    if (g == null) {
        return
    }
    def m = g.openManagement()
    def open = new ArrayList(m.getOpenInstances())
    m.rollback()
    out[n] = [open: open, stale: open.findAll { id -> !id.endsWith("(current)") && !live.any { id.contains(it) } }]
}
return out
