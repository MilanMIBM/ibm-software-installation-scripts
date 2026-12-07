// Password rotation step 4 (after the Secret update, ALTER ROLE, and the mounted file refresh):
// copy storage.password from the mounted configmgmt.properties into the stored template and
// every graph configuration, so the password never travels in a request. No bindings.
// Returns the number of configurations updated.
def p = new Properties()
new File("/etc/opt/jg/configmgmt.properties").withReader { p.load(it) }
def pw = p.getProperty("storage.password")
if (!pw) {
    throw new IllegalStateException("storage.password missing in /etc/opt/jg/configmgmt.properties")
}
def m = new HashMap()
m.put("storage.password", pw)
def conf = new org.apache.commons.configuration2.MapConfiguration(m)
def n = 0
if (ConfiguredGraphFactory.getTemplateConfiguration() != null) {
    ConfiguredGraphFactory.updateTemplateConfiguration(conf)
    n++
}
ConfiguredGraphFactory.getGraphNames().each { g ->
    ConfiguredGraphFactory.updateConfiguration(g, conf)
    n++
}
return n
