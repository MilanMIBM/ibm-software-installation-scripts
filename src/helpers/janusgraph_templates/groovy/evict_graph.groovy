// Remove a (dropped) graph from this server's JanusGraphManager cache. The <name>_traversal
// binding stays until the server restarts.
// Bindings: name (String). Returns "evicted" or "absent".
def mgr = org.janusgraph.graphdb.management.JanusGraphManager.getInstance()
def g = mgr.getGraph(name)
if (g == null) {
    return "absent"
}
mgr.removeGraph(name)
try { g.close() } catch (Exception ignored) { }
return "evicted"
