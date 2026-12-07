// Replace the Gremlin Server user's password in the credentials graph with the one in the
// mounted Secret (/etc/opt/jg-gremlin), so the password never travels in a request.
// Run in a Gremlin Console JVM inside the pod (gremlin.sh -e), NOT through the server: the server only
// knows the old password until this finishes. The console evaluates -e scripts one line at a time, so
// no `def` locals and no multi-line blocks. Verified live (TinkerPop 3.8, JanusGraph 1.2.0).
import org.apache.tinkerpop.gremlin.groovy.jsr223.dsl.credential.CredentialTraversalSource
user = new File("/etc/opt/jg-gremlin/username").text.trim()
pw = new File("/etc/opt/jg-gremlin/password").text.trim()
graph = org.janusgraph.core.JanusGraphFactory.open("/etc/opt/jg/credentials.properties")
creds = graph.traversal(CredentialTraversalSource.class)
creds.users(user).drop().iterate()
creds.user(user, pw).iterate()
graph.tx().commit()
graph.close()
System.exit(0)
