// Attach or detach an existing OpenSearch/Elasticsearch index backend ("search") on the
// ConfiguredGraphFactory template and every graph's stored configuration.
// Credentials come from the mounted Secret /etc/opt/jg-index (username, password, truststore.p12,
// truststore-password), never from the request.
// Bindings: action (attach|detach), settings (Map of non-secret index.search.* keys),
//           withAuth (boolean), withTrustStore (boolean). Returns the number of configurations changed.
// attach: merge the keys (updateConfiguration merges). detach: rebuild each configuration without
// index.search.* (removeConfiguration + createConfiguration), because merging cannot remove keys.
// Restart the pods afterwards so the cached graphs reopen with the new configuration.
def n = 0
def secrets = [:]
if (action == "attach") {
    def read = { String f -> new File("/etc/opt/jg-index/" + f).text.trim() }
    secrets.putAll(settings)
    if (withAuth) {
        secrets["index.search.elasticsearch.http.auth.type"] = "basic"
        secrets["index.search.elasticsearch.http.auth.basic.username"] = read("username")
        secrets["index.search.elasticsearch.http.auth.basic.password"] = read("password")
    }
    if (withTrustStore) {
        secrets["index.search.elasticsearch.ssl.enabled"] = "true"
        secrets["index.search.elasticsearch.ssl.truststore.location"] = "/etc/opt/jg-index/truststore.p12"
        secrets["index.search.elasticsearch.ssl.truststore.password"] = read("truststore-password")
    }
    def conf = new org.apache.commons.configuration2.MapConfiguration(new HashMap(secrets))
    if (ConfiguredGraphFactory.getTemplateConfiguration() != null) {
        ConfiguredGraphFactory.updateTemplateConfiguration(conf)
        n++
    }
    ConfiguredGraphFactory.getGraphNames().each { g ->
        ConfiguredGraphFactory.updateConfiguration(g, conf)
        n++
    }
    return n
}
if (action == "detach") {
    def strip = { cfg ->
        def m = new HashMap()
        cfg.getKeys().each { k -> if (!k.startsWith("index.search.")) m.put(k, cfg.getProperty(k)) }
        return new org.apache.commons.configuration2.MapConfiguration(m)
    }
    def tpl = ConfiguredGraphFactory.getTemplateConfiguration()
    if (tpl != null) {
        def c = strip(tpl)
        ConfiguredGraphFactory.removeTemplateConfiguration()
        ConfiguredGraphFactory.createTemplateConfiguration(c)
        n++
    }
    new ArrayList(ConfiguredGraphFactory.getGraphNames()).each { g ->
        def c = strip(ConfiguredGraphFactory.getConfiguration(g))
        ConfiguredGraphFactory.removeConfiguration(g)
        ConfiguredGraphFactory.createConfiguration(c)
        n++
    }
    return n
}
throw new IllegalArgumentException("action must be attach or detach")
