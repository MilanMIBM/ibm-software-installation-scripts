// Force-close JanusGraph instances left behind by pods that no longer exist (crash, OOM kill,
// --force delete). They block index registration (an index stays INSTALLED).
// graph.management-auto-close-stale-instances does not clear them.
// Bindings: live (List of live pod names). An instance id embeds the pod's host name.
// Returns a map: graph name -> list of closed instance ids.
def out = [:]
def mgr = org.janusgraph.graphdb.management.JanusGraphManager.getInstance()
def names = new ArrayList(ConfiguredGraphFactory.getGraphNames())
names.add("ConfigurationManagementGraph")
names.each { n ->
    def g = mgr.getGraph(n)
    if (g == null && n != "ConfigurationManagementGraph") {
        g = ConfiguredGraphFactory.open(n)
    }
    if (g == null) {
        return
    }
    def m = g.openManagement()
    def closed = []
    m.getOpenInstances().each { id ->
        if (!id.endsWith("(current)") && !live.any { id.contains(it) }) {
            m.forceCloseInstance(id)
            closed << id
        }
    }
    m.commit()
    out[n] = closed
}
return out
