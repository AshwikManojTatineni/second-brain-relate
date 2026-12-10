"""Fixed, parameterized Cypher used by the app. Nothing here is built from user text."""

# Group saves by canonical topic, ordered by current save status, action strength and recency.
SORT_SAVES = """
MATCH (p:Profile {id:$profile})-[:HAS_SIGNAL]->(a:Activity)-[:ON_CONTENT]->(c:Content)
WHERE a.status = 'active'
OPTIONAL MATCH (a)-[:HAS_TOPIC]->(t:Topic)
WITH t, a, c,
     CASE a.action WHEN 'save' THEN 3 WHEN 'capture' THEN 2.5 WHEN 'revisit' THEN 2
                   WHEN 'like' THEN 1.5 WHEN 'share' THEN 1 ELSE 0 END AS strength
RETURN coalesce(t.name, '(no topic)') AS topic, coalesce(t.generic, false) AS generic,
       c.title AS title, a.action AS action, a.active AS active, a.occurred_at AS occurred_at
ORDER BY topic, active DESC, strength DESC, occurred_at DESC
LIMIT $limit
"""

# Distinct content that shares any cue (generic cues may retrieve, not link).
FIND_SIGNAL_NEIGHBORS = """
MATCH (c:Content {id:$cid})<-[:ON_CONTENT]-(a:Activity {active:true, status:'active'})-[:HAS_CUE]->(k:Cue)
      <-[:HAS_CUE]-(b:Activity {active:true, status:'active'})-[:ON_CONTENT]->(d:Content)
WHERE d.id <> c.id
RETURN DISTINCT d.id AS cid
LIMIT $limit
"""

CONTENT_SIGNALS = """
MATCH (c:Content)<-[:ON_CONTENT]-(a:Activity {active:true, status:'active'})
WHERE c.id IN $ids
OPTIONAL MATCH (a)-[r:HAS_CUE]->(k:Cue)
RETURN c.id AS cid, c.title AS title, c.kind AS kind,
       collect(DISTINCT {id:a.id, action:a.action, at:a.occurred_at, day:a.day}) AS acts,
       collect(DISTINCT {id:k.id, name:k.name, kind:k.kind, generic:k.generic, conf:r.confidence}) AS cues
"""

# Bounded neighbourhood around touched content plus every member of clusters they belong to.
GET_CLUSTER_CONTEXT = """
MATCH (c:Content) WHERE c.id IN $ids
OPTIONAL MATCH (c)<-[:ON_CONTENT]-(:Activity)-[:REPEATED_CUE_IN*1..3]-(:Activity)-[:ON_CONTENT]->(n:Content)
OPTIONAL MATCH (c)<-[:ON_CONTENT]-(:Activity)<-[:HAS_MEMBER]-(cl:InterestCluster)-[:HAS_MEMBER]->(:Activity)-[:ON_CONTENT]->(m:Content)
RETURN collect(DISTINCT c.id) + collect(DISTINCT n.id) + collect(DISTINCT m.id) AS ids,
       collect(DISTINCT cl.id) AS clusters
"""

GET_CLUSTER_NEIGHBORS = """
MATCH (c:Content) WHERE c.id IN $ids
MATCH (c)<-[:ON_CONTENT]-(:Activity)-[:REPEATED_CUE_IN*1..3]-(:Activity)-[:ON_CONTENT]->(n:Content)
RETURN DISTINCT n.id AS id
"""

GET_CLUSTER_MEMBERSHIP = """
MATCH (c:Content) WHERE c.id IN $ids
MATCH (c)<-[:ON_CONTENT]-(:Activity)<-[:HAS_MEMBER]-(cl:InterestCluster)-[:HAS_MEMBER]->(:Activity)-[:ON_CONTENT]->(m:Content)
WHERE coalesce(cl.origin,'graph') <> 'user'
RETURN DISTINCT cl.id AS id, m.id AS member
"""

CLUSTER_DETAIL = """
MATCH (p:Profile {id:$profile})-[:HAS_INTEREST]->(cl:InterestCluster)
WHERE $cluster IS NULL OR cl.id = $cluster
OPTIONAL MATCH (cl)-[m:HAS_MEMBER]->(a:Activity)-[:ON_CONTENT]->(c:Content)
RETURN cl.id AS id, cl.label AS label, cl.kind AS kind, cl.rep_cues AS rep_cues, cl.size AS size,
       cl.days AS days, cl.first_day AS first_day, cl.latest_day AS latest_day, cl.score AS score,
       cl.coherence AS coherence, cl.research_ready AS research_ready, cl.status AS status,
       cl.revision AS revision, coalesce(cl.archived,false) AS archived, coalesce(cl.origin,'graph') AS origin,
       collect(DISTINCT {activity:a.id, action:a.action, day:a.day, title:c.title, role:m.role}) AS members
ORDER BY coalesce(cl.archived,false), cl.status, cl.score DESC
"""

EVIDENCE_PATHS = """
MATCH (cl:InterestCluster {id:$cluster})-[:HAS_MEMBER]->(a:Activity)-[r:REPEATED_CUE_IN]->(b:Activity)<-[:HAS_MEMBER]-(cl)
MATCH (a)-[:ON_CONTENT]->(ca:Content), (b)-[:ON_CONTENT]->(cb:Content)
RETURN ca.title AS from_title, a.day AS from_day, cb.title AS to_title, b.day AS to_day,
       r.shared_cue_names AS shared, r.score AS score, r.chronology AS chronology
ORDER BY r.score DESC
LIMIT $limit
"""

GET_GOAL_CONTEXT = """
MATCH (p:Profile {id:$profile})-[:HAS_GOAL]->(g:GoalCard)-[:FOR_CLUSTER]->(cl:InterestCluster)
WHERE $cluster IS NULL OR cl.id = $cluster
RETURN g.id AS id, g.revision AS revision, g.status AS status, g.tier AS tier, g.title AS title,
       g.rationale AS rationale, g.freshness_days AS freshness_days, cl.id AS cluster_id,
       cl.label AS cluster_label, cl.revision AS cluster_revision, g.public_scope AS public_scope,
       coalesce(g.priority, 50) AS priority, coalesce(g.origin, 'suggested') AS origin
ORDER BY g.status, g.revision DESC
"""

# Open, stale or disputed questions under confirmed goals; answered-and-fresh ones are skipped.
FIND_RESEARCH_GAPS = """
MATCH (p:Profile {id:$profile})-[:HAS_GOAL]->(g:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->(cl:InterestCluster)
MATCH (cl)-[:MOTIVATES]->(q:Question)
WHERE q.status IN ['open','stale','disputed'] AND cl.status = 'active' AND coalesce(cl.archived,false) = false
OPTIONAL MATCH (q)-[:ANSWERED_BY]->(c:Claim {status:'verified'})
RETURN q.id AS id, q.text AS text, q.status AS status, q.priority AS priority, q.kind AS kind,
       q.cues AS cues, cl.id AS cluster_id, cl.score AS cluster_score, cl.label AS cluster_label,
       g.id AS goal_id, g.revision AS goal_revision, g.tier AS tier, g.public_scope AS public_scope,
       coalesce(g.priority, 50) AS goal_priority,
       count(c) AS verified_claims
ORDER BY CASE q.status WHEN 'disputed' THEN 0 WHEN 'stale' THEN 1 ELSE 2 END, coalesce(g.priority, 50) DESC, q.priority DESC, q.id
LIMIT $limit
"""

GET_CLAIM_EVIDENCE = """
MATCH (q:Question {id:$question})-[:ANSWERED_BY]->(c:Claim)-[s:SUPPORTED_BY]->(src:Source)
RETURN c.id AS claim_id, c.text AS text, c.status AS status, c.rea_label AS rea_label,
       c.limitations AS limitations, c.aspect AS aspect, c.polarity AS polarity,
       c.verified_at AS verified_at, src.url AS url, src.title AS source_title,
       s.locator AS locator, s.excerpt AS excerpt, c.run_id AS run_id
ORDER BY c.status, c.id
"""

EXPLAIN_RUN = """
MATCH (r:ResearchRun {id:$run})-[:INVESTIGATES]->(q:Question)<-[:MOTIVATES]-(cl:InterestCluster)
OPTIONAL MATCH (r)-[:UNDER_GOAL]->(g:GoalCard)
OPTIONAL MATCH (r)-[:CONSIDERED]->(a:Activity)-[:ON_CONTENT]->(c:Content)
OPTIONAL MATCH (a)-[:HAS_CUE]->(k:Cue) WHERE k.name IN cl.rep_cues
RETURN r.id AS run, r.backend AS backend, r.provider AS provider, r.model AS model, r.status AS status,
       r.started_at AS started_at, r.cluster_revision AS cluster_revision, r.goal_revision AS goal_revision,
       r.query AS query, r.usage AS usage, q.id AS question_id, q.text AS question,
       cl.id AS cluster_id, cl.label AS cluster, g.title AS goal, g.tier AS tier,
       collect(DISTINCT {activity:a.id, title:c.title, day:a.day, action:a.action, cue:k.name}) AS signals
"""
