// Drop one graph: its keyspace, its stored configuration, and this server's cached instance.
// Other replicas keep the graph cached and bound; run evict_graph.groovy on each of them.
// Bindings: name (String). Returns "dropped" or "absent".
if (!ConfiguredGraphFactory.getGraphNames().contains(name)) {
    return "absent"
}
ConfiguredGraphFactory.drop(name)
return "dropped"
