export const laneLabels = { control: "Without the lever", candidate: "With the lever" };

export const pages = {
  prompt_caching: {
    question: "Can the model reuse work on the input?",
    intro: "Same questions, model and policies. Can the model reuse work on the input?",
    baseline: "Put each new question before the shared policies. The leading text changes, so reuse is less likely.",
    receipt: "Compare tokens written to cache with tokens read from cache. Inspect any request to see the actual usage.",
    acceptance: "A support answer passes if it meets the required facts, policy citations and decision checks.",
  },
  model_routing: {
    question: "Does the cost of choosing a model pay off?",
    intro: "The same support questions and policies in both lanes. Does the cost of choosing a model pay off?",
    baseline: "Send every question to the larger, more capable model, even when a smaller model could handle it.",
    receipt: "Check which model answered, what the route cost and whether the answer passed.",
    acceptance: "A support answer passes if it meets the required facts, policy citations and decision checks.",
  },
  response_cache: {
    question: "Can a saved answer replace a fresh one without changing the facts?",
    intro: "The same support questions in both lanes. Can a saved answer replace a fresh one without changing the facts?",
    baseline: "Generate every answer from scratch. Both lanes disable model input caching on the supported deployment.",
    receipt: "A hit skips generation, not grading. The ledger reports input-cache reads and writes separately.",
    acceptance: "A saved or fresh answer faces the same checks for the current question.",
  },
  retry_killswitch: {
    question: "Which failures are worth another attempt?",
    intro: "The same invoices, checks and simulated currency tool in both lanes. Which failures are worth another attempt?",
    baseline: "Keep making attempts even when the error repeats, until the safety ceiling or the presenter stops further attempts.",
    receipt: "A human handoff explains why processing stopped and what input is needed. It does not count as a pass.",
    acceptance: "An invoice is accepted only if it passes the app’s validation and the reviewer approves it.",
  },
  scoreboard: {
    intro: "Compare the latest runs mode by mode. Then estimate what the cost of accepted outcomes means for one power user’s seat.",
  },
};

const attemptSetup = [
  "Run the same extraction, currency check and validation in both lanes. The app simulates the currency tool; it always fails for USD and EUR in this demo.",
  "On a later attempt, recalculate derived amounts only when both extractions agree on the printed inputs. Then validate and review the result.",
  "Record repeated fields and error codes. Show whether each attempt corrected a failure or repeated work.",
];

export const experiments = {
  default: {
    when: "Choose this when many questions use the same policies but need fresh answers. A shared prefix can save input work; the model still generates each answer.",
    change: "Put the same policies first so the model can reuse them. It still answers every question.",
    watch: "Look for cache writes and reads. A warm prefix can hit on the first request. A hit still generates the answer, so it is not always faster.",
    steps: [
      "Keep the model, reasoning effort, support rules and answer checks the same in both lanes.",
      "Put shared instructions and policies before the question. Keep that text byte-for-byte identical; use cache settings the model supports.",
      "Check the actual usage for cache reads and writes, not just a cache setting. Compare cost per accepted answer.",
    ],
  },
  direct_router: {
    when: "Choose this for fresh inputs: the ticket comes before the policies. Decision sends confident routine questions straight to the small model and the rest to the frontier model, without a second router.",
    change: "Classify once, then call the selected Foundry agent directly: the small model for confident routine requests, GPT-6.1 Sol for hard or uncertain ones. There is no second model-router step.",
    watch: "Compare choosing time with answer time and check the output tokens. A shorter accepted answer can save generation time; a cheaper model is not automatically faster.",
    steps: [
      "Send only the question to Decision. Choose the small model only when the recommendation meets the confidence threshold.",
      "Call the selected version-pinned agent directly with the full policies. Put unique ticket text first in both lanes and disable input caching where the model supports it.",
      "Include classification and answer time and cost. Check the answer profile in Inspect. Withhold the verdict if either lane reports input-cache reads or writes.",
    ],
  },
  foundry_router: {
    when: "Choose this to test Foundry’s model pools on fresh inputs. Decision picks the low-cost pool for confident routine questions and the quality pool otherwise. Include the router fee and any cache writes.",
    change: "Classify the question, then use Foundry Model Router to send confident routine cases to the small model and hard or uncertain cases to GPT-6.1 Sol.",
    watch: "Compare the time spent choosing and answering. Check for zero cache reads; the router can still write to cache, and those charges count.",
    steps: [
      "Keep the full policies and grading rules. Put the unique ticket and question before the shared policies. Disable prompt caching only on the direct baseline, where supported.",
      "Use the classifier on question text alone. Confident routine cases get the low-cost pool; hard or uncertain cases keep the baseline model in the quality pool.",
      "Check the mode and model in each response. Include classification, routing, generation and any router cache writes. Withhold the verdict if either lane reads cached input or the baseline writes it.",
    ],
  },
  decision_router: {
    when: "Choose this when tickets share a reusable policy prefix. Decision sees only the question; the selected answer model gets the policies first, so input-cache reuse can affect the cost.",
    change: "The app classifies the question before attaching policies. Only a confident small-model choice takes the cheaper route.",
    watch: "Check the selected tier, confidence and decision cost. Low confidence or a hard question goes to the frontier model.",
    steps: [
      "Send only the question to the Decision service. Ask if it needs the small or frontier tier.",
      "Use the small model only when it is recommended at or above the confidence threshold. Otherwise use the frontier model.",
      "Attach the full policy text for the answer. Count both the decision call and the answer call when you compare cost.",
    ],
  },
  small_all: {
    when: "Choose this to check whether the small model is good enough on its own. Every ticket gets the shared policies and the small model, even hard cases; there is no classifier or escalation.",
    counterexample: true,
    change: "Send every question to the small model, including questions that combine policies. No classifier or router is used.",
    watch: "This tests whether the cheapest route is enough. Compare passes as well as price; a quality drop is not guaranteed.",
    steps: [
      "Keep the workload, full policy prompt and grading rules the same.",
      "Use only the small model in the changed lane, with no route to a more capable model.",
      "Check every answer, especially multi-policy cases. Do not assume a quality drop or choose by total cost alone.",
    ],
  },
  fact_guarded: {
    when: "Choose this for repeated questions where a fact changes the answer, such as a refund to a card versus account credit. Only matching facts reuse an answer; ambiguous questions get a fresh one.",
    change: "Reuse only when the topic and facts match. Call the answer model only on a miss or bypass, never on a hit.",
    watch: "A reworded card-refund question can reuse an answer; account credit needs a different one. Ambiguous questions bypass the cache.",
    steps: [
      "On supported GPT Standard deployments, set explicit prompt caching with no breakpoints in both lanes to isolate saved-answer reuse.",
      "Allow caching only for known questions with one clear topic and all key facts resolved.",
      "Put the topic, facts, language, policy version and answer deployment into the key. A card refund and account credit need different keys.",
      "Return saved answers without calling the answer model on a hit. Generate on a miss or bypass; store only when there is a usable key.",
    ],
  },
  naive: {
    when: "Choose this to see how a wrong hit happens. Each lookup pays for an embedding, but similar wording can return a card-refund answer for an account-credit question.",
    counterexample: true,
    change: "Reuse by similarity without checking the facts. Only a miss calls the answer model, but every lookup has a cost.",
    watch: "Card and account-credit refunds may sound alike but have different timelines. Check any reused answer for a miss.",
    steps: [
      "Use the same prompt-cache settings as the baseline. Input caching is separate from reusing a complete answer.",
      "Turn each question into a numeric representation called an embedding. Compare it to saved questions.",
      "Reuse the closest answer above the similarity threshold. Only a miss calls the answer model, but every lookup has an embedding cost.",
      "Grade the saved answer against the current question, including facts such as refund destination or plan.",
    ],
  },
  guardrails: {
    when: "Choose this when another reading might fix an invoice. Allow one attempt plus up to two retries; stop sooner on success or at the token budget. Hand off unresolved invoices.",
    change: "Make up to three attempts per invoice. If the invoice still fails, stop and show a human handoff.",
    watch: "Another attempt can fix an extraction error, but the simulated currency outage needs a verified rate. Compare Attempt 3 with the baseline safety ceiling.",
    steps: [
      ...attemptSetup,
      "Stop after Attempt 3 or sooner at the document token budget. An authorized presenter can stop extra baseline attempts without stopping this lane.",
    ],
  },
  no_retries: {
    when: "Choose this when a person should handle the first failure. Make one attempt, with no retries; even a recoverable invoice goes to review if that attempt fails.",
    counterexample: true,
    change: "Allow one attempt per invoice. Accept invoices that pass the checks and hand off any failures.",
    watch: "Look at the recoverable invoices. Fewer calls can mean more handoffs and a higher cost per accepted invoice.",
    steps: [
      "Use the same extraction and checks in both lanes. The simulated currency tool still fails for USD and EUR.",
      "Send any failed first attempt to a person along with the errors.",
      "Count invoices saved by a later attempt in the other lane before judging what the reduced spend bought you.",
    ],
  },
  tight: {
    when: "Choose this when limiting spend matters more than recovering every invoice. Allow at most three attempts; after a failure, stop on repeated evidence, the token budget or the spend cap. The last paid attempt can cross the cap.",
    counterexample: true,
    change: "Add a small spend cap per invoice on top of the evidence and token limits. The app checks it after each paid attempt.",
    watch: "Look for where the cap triggers. It can stop a runaway loop, but it can also stop a recoverable invoice too soon.",
    steps: [
      ...attemptSetup,
      "Stop at repeated evidence, the document token limit or Attempt 3, even if the document still fails.",
      "Check the spend cap after each failed attempt. One paid attempt can cross it; a cap is not a refund. Compare handoffs with invoices that pass on a later attempt.",
    ],
  },
};

export const supportAgentNote = "The app manages caching and decides when to call the answer service. A response-cache hit skips the answer agent; a miss or a bypass calls it.";
export const orchestrationNote = "A Foundry agent generates a response where configured. The app handles cache lookups, Decision calls, the simulated currency tool, validation and attempt limits outside the agent.";

export const responsesExample = `# Get the active agent version and a Microsoft Entra token for the project.
reference = {
    "type": "agent_reference",
    "name": agent_name,
    "version": active_version,
}
response = await http.post(
    f"{project_endpoint}/openai/v1/responses",
    headers={"Authorization": f"Bearer {project_token}"},
    json={"agent_reference": reference, "input": input_messages,
          "store": False, **cache_options},
)
response.raise_for_status()
receipt = response.json()
# Verify the returned agent_reference before attributing the response.
response_id = receipt["id"]
model = receipt["model"]
usage = receipt["usage"]
input_details = usage.get("input_tokens_details") or {}
cached = input_details.get("cached_tokens", 0)
written = input_details.get("cache_write_tokens", 0)`;
