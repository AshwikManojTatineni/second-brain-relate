// Interest map: traversal queries for Neo4j / AuraDB after `second-brain push-neo4j`.
// Graph shape (written by `second-brain map --rebuild`, mirrored by relate push):
//   (:Profile)-[:HAS_GROUP]->(:InterestGroup {label, top_cues, size, k, silhouette})
//   (:InterestGroup)-[:GROUPS {similarity}]->(:InterestCluster {kmeans_group, embedding})
//   (:InterestCluster)-[:SIMILAR_TO {score, shared}]->(:InterestCluster)
//   (:InterestCluster)-[:HAS_MEMBER]->(:Activity)-[:ON_CONTENT]->(:Content)
//   (:GoalCard {status, priority})-[:FOR_CLUSTER]->(:InterestCluster)-[:MOTIVATES]->(:Question)
// Set $profile to your profile id (e.g. :param profile => 'ash').

// 1. Overview: every k-means group with its interests, strongest first.
MATCH (:Profile {id:$profile})-[:HAS_GROUP]->(g:InterestGroup)-[m:GROUPS]->(cl:InterestCluster)
WITH g, cl, m ORDER BY m.similarity DESC
RETURN g.label AS grp, g.size AS size, collect(cl.label)[..8] AS interests
ORDER BY size DESC;

// 2. Traverse group -> interest -> activity -> content (what you actually saved).
MATCH (:Profile {id:$profile})-[:HAS_GROUP]->(g:InterestGroup)-[:GROUPS]->(cl:InterestCluster)
      -[:HAS_MEMBER {role:'core'}]->(a:Activity)-[:ON_CONTENT]->(c:Content)
WHERE g.label CONTAINS $cue
RETURN g.label, cl.label, a.action, c.title LIMIT 25;

// 3. Walk outward from one interest through SIMILAR_TO, up to 2 hops, across groups.
MATCH (start:InterestCluster {label:$interest})
MATCH p = (start)-[:SIMILAR_TO*1..2]-(other:InterestCluster)
WITH other, min(length(p)) AS hops,
     reduce(s = 1.0, r IN relationships(p) | s * r.score) AS strength
MATCH (g:InterestGroup)-[:GROUPS]->(other)
RETURN other.label, g.label AS grp, hops, round(max(strength), 3) AS strength
ORDER BY hops, strength DESC LIMIT 20;

// 4. Bridges: interests linked to interests in a different group (cross-interest ideas).
MATCH (g1:InterestGroup)-[:GROUPS]->(a:InterestCluster)-[r:SIMILAR_TO]-(b:InterestCluster)<-[:GROUPS]-(g2:InterestGroup)
WHERE g1 <> g2 AND a.id < b.id
RETURN a.label, g1.label, b.label, g2.label, r.score, r.shared ORDER BY r.score DESC LIMIT 20;

// 5. Shortest path between two interests through the similarity graph.
MATCH (a:InterestCluster {label:$from}), (b:InterestCluster {label:$to})
MATCH p = shortestPath((a)-[:SIMILAR_TO*..6]-(b))
RETURN [n IN nodes(p) | n.label] AS path, [r IN relationships(p) | r.shared] AS via;

// 6. Kept goals by group and priority, with their approach-guide questions.
MATCH (g:InterestGroup)-[:GROUPS]->(cl)<-[:FOR_CLUSTER]-(goal:GoalCard {status:'confirmed'})
OPTIONAL MATCH (cl)-[:MOTIVATES]->(q:Question)
RETURN g.label, goal.title, coalesce(goal.priority, 50) AS priority, collect(q.text) AS questions
ORDER BY priority DESC;

// 7. Optional, needs the GDS plugin (not on AuraDB Free): recompute k-means in Neo4j
//    on the same 64-d embeddings and compare it with the stored grouping.
// CALL gds.graph.project('interests', {InterestCluster: {properties: 'embedding'}}, '*');
// CALL gds.kmeans.stream('interests', {nodeProperty:'embedding', k:12, randomSeed:42})
// YIELD nodeId, communityId
// RETURN communityId, collect(gds.util.asNode(nodeId).label)[..8] AS interests ORDER BY communityId;
// CALL gds.knn.stream('interests', {nodeProperties:['embedding'], topK:3, randomSeed:42, concurrency:1})
// YIELD node1, node2, similarity RETURN gds.util.asNode(node1).label, gds.util.asNode(node2).label, similarity LIMIT 20;
// CALL gds.graph.drop('interests');
