// Create or update the ConfiguredGraphFactory template configuration server-side, so no
// password travels in the request: start from the mounted configmgmt.properties, drop the
// keys that belong to the management graph only, then add the template-only extras.
// Bindings: extraJson (String, JSON object of extra template properties, may be "{}").
// Returns "created" or "updated".
def p = new Properties()
new File("/etc/opt/jg/configmgmt.properties").withReader { p.load(it) }
["gremlin.graph", "graph.graphname", "storage.cql.keyspace"].each { p.remove(it) }
def m = new HashMap()
p.each { k, v -> m.put(k as String, v as String) }
def extra = new groovy.json.JsonSlurper().parseText(extraJson ?: "{}")
extra.each { k, v -> m.put(k as String, v as String) }
def conf = new org.apache.commons.configuration2.MapConfiguration(m)
if (ConfiguredGraphFactory.getTemplateConfiguration() == null) {
    ConfiguredGraphFactory.createTemplateConfiguration(conf)
    return "created"
}
ConfiguredGraphFactory.updateTemplateConfiguration(conf)
return "updated"
