import json
import requests
from decouple import config


class GeminiAIService:
    """
    AI service powered by Google Gemini (REST API via requests).
    """

    ICEBERG_COMPETENCY_LAYERS = [
        {
            "key": "self_image",
            "label": "Self-Image",
            "focus": "how the candidate perceives their own identity, strengths, limitations, confidence, and response to failure or critical feedback",
        },
        {
            "key": "social_role",
            "label": "Social Role",
            "focus": "how the candidate sees their role in a team, collaboration, leadership, ownership, and handling interpersonal or technical disagreements",
        },
        {
            "key": "traits",
            "label": "Traits",
            "focus": "consistent behavioral patterns such as adaptability, resilience under pressure, accountability, curiosity, and composure during ambiguity",
        },
        {
            "key": "motives",
            "label": "Motives",
            "focus": "underlying intrinsic drivers such as achievement, impact, integrity, continuous learning, and commitment to quality",
        },
    ]

    @classmethod
    def normalize_interview_type(cls, raw_type: str) -> str:
        """Normalize incoming interview_type values to one of the 3 canonical modes."""
        val = (raw_type or "technical").strip().lower()
        mapping = {
            "technical": "technical",
            "technical interview": "technical",
            "purely technical": "technical",
            "technical_psychometric": "technical_psychometric",
            "technical + psychometric": "technical_psychometric",
            "psychometric": "psychometric",
            "purely psychometric": "psychometric",
            "behavioral round": "psychometric",
        }
        return mapping.get(val, "technical")

    @classmethod
    def get_question_plan(cls, interview_type: str, question_index: int, total_questions: int) -> tuple:
        """
        Return (question_type, iceberg_layer_dict_or_None) for a given question_index.
        Enforces:
          - 'technical': 100% technical
          - 'technical_psychometric': 70% technical / 30% psychometric (Iceberg Model, tech-situational)
          - 'psychometric': 100% psychometric (Iceberg Model, zero technical assessment)
        """
        mode = cls.normalize_interview_type(interview_type)
        total = max(1, int(total_questions or 5))
        idx = max(0, int(question_index or 0))
        layers = cls.ICEBERG_COMPETENCY_LAYERS

        if mode == "psychometric":
            return ("psychometric", layers[idx % len(layers)])

        if mode == "technical_psychometric":
            if total == 1:
                return ("technical", None)
            psych_count = max(1, round(total * 0.3))
            # Distribute psychometric slots evenly across the interview (e.g. indices near 30%, 60%, 90%)
            psych_indices = set()
            for k in range(1, psych_count + 1):
                slot = min(total - 1, max(0, round(k * total / (psych_count + 1))))
                while slot in psych_indices and slot + 1 < total:
                    slot += 1
                psych_indices.add(slot)
            if idx in psych_indices:
                psych_order = sorted(psych_indices).index(idx)
                return ("psychometric", layers[psych_order % len(layers)])
            return ("technical", None)

        return ("technical", None)

    def __init__(self):
        self.api_key = config('GEMINI_API_KEY', default='') or config('GEMINI_API', default='')
        raw_model = config('GEMINI_MODEL', default='gemini-flash-latest').strip()
        self.model = raw_model[7:] if raw_model.startswith('models/') else raw_model

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #

    def _call_gemini(
        self,
        prompt: str,
        system_instruction: str = None,
        temperature: float = 0.6,
        response_mime_type: str = None,
    ) -> str:
        """Call Google Gemini generateContent REST API and return text."""
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is not configured.")

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent?key={self.api_key}"
        generation_config = {"temperature": temperature}
        if response_mime_type:
            generation_config["responseMimeType"] = response_mime_type

        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": generation_config,
        }
        if system_instruction:
            payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}

        resp = requests.post(url, json=payload, timeout=(15, 60))
        resp.raise_for_status()
        data = resp.json()

        candidates = data.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini returned no candidates: {data}")

        parts = candidates[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise RuntimeError(f"Gemini returned empty text: {data}")
        return text

    def _chat_json(self, prompt: str) -> dict:
        """Call Gemini and parse the response as JSON."""
        raw = self._call_gemini(
            prompt=prompt,
            system_instruction="You must output strictly valid JSON. Do not include any text outside the JSON object. Do not include markdown formatting like ```json.",
            temperature=0.3,
            response_mime_type="application/json",
        )

        # Clean up common markdown formatting if the LLM ignored instructions
        if raw.startswith("```json"):
            raw = raw[7:]
        elif raw.startswith("```"):
            raw = raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3]

        return json.loads(raw.strip())

    def _chat_text(self, prompt: str, temperature: float = 0.6) -> str:
        """Call Gemini and return plain text."""
        return self._call_gemini(prompt=prompt, temperature=temperature)

    # ------------------------------------------------------------------ #
    # Public methods
    # ------------------------------------------------------------------ #

    def process_screening(self, jd_text: str, resume_text: str) -> dict:
        """
        Extracts information from JD and Resume and calculates ATS score.
        """
        prompt = f"""
You are an expert HR Analyst and ATS (Applicant Tracking System).
Analyze the following Job Description (JD) and Candidate Resume.

--- JOB DESCRIPTION ---
{jd_text}

--- CANDIDATE RESUME ---
{resume_text}

--- TASK ---
1. Extract Job Details (Role, Department, Required Skills).
2. Extract Candidate Details (Name, Email, Skills).
3. Calculate an ATS Match Score (0-100) based on how well the resume matches the JD.
4. Provide 2-3 "Key Highlights" (strengths).

Return ONLY a valid JSON object with this structure:
{{
    "job_config": {{
        "title": "Extracted Job Title",
        "department": "Extracted Department",
        "skills": ["Skill1", "Skill2"]
    }},
    "candidate_details": {{
        "name": "Candidate Full Name",
        "email": "Candidate Email",
        "ats_score": 85,
        "skills": ["Skill1", "Skill2"],
        "highlights": ["Highlight 1", "Highlight 2"],
        "experience": [
            {{
                "role": "Job Title",
                "company": "Company Name",
                "duration": "e.g. 2 Years",
                "description": "Brief summary of achievements"
            }}
        ],
        "education": [
            {{
                "degree": "Degree Name",
                "school": "University Name",
                "year": "Graduation Year"
            }}
        ],
        "strengths": ["Strength 1", "Strength 2"],
        "concerns": ["Potential Concern 1"]
    }}
}}
"""
        try:
            print("DEBUG: Calling Gemini service (process_screening)...")
            return self._chat_json(prompt)
        except Exception as e:
            print(f"Gemini Error (process_screening): {e}")
            return {
                "error": str(e),
                "job_config": {"title": "Extraction Failed", "department": "N/A", "skills": []},
                "candidate_details": {
                    "name": "N/A",
                    "email": "N/A",
                    "skills": [],
                    "highlights": [f"Error: {str(e)}"],
                    "experience": [],
                    "education": [],
                    "strengths": [],
                    "concerns": []
                },
            }

    def evaluate_answer(self, question_text: str, answer_text: str, question_type: str = 'technical', iceberg_layer: dict = None, target_accent: str = 'neutral') -> dict:
        """
        Evaluates a candidate's answer and returns scoring dimensions,
        combining interview mode (Technical vs Psychometric Iceberg Competency Model)
        and target accent evaluation.
        """
        safe_question = question_text[:2000] if question_text else ""
        safe_answer = answer_text[:6000] if answer_text else ""

        if question_type == 'psychometric':
            layer_label = iceberg_layer.get("label", "Self-Image & Behavior") if iceberg_layer else "Self-Image & Behavior"
            rubric_block = f"""
This is a PSYCHOMETRIC / BEHAVIORAL question based on the Iceberg Competency Model (Focus Layer: {layer_label}).
Do NOT penalize for lack of low-level technical syntax or coding details.
Score the answer from 0 to 100 on three dimensions, keeping your lenient, supportive baseline in mind:
1. Relevance  – does the response directly address the behavioral/situational dilemma or self-reflection prompt?
2. Accuracy   – (Behavioral Depth & Self-Awareness) does the candidate show honest self-image, accountability, emotional maturity, and alignment with the {layer_label} competency?
3. Clarity    – is the reflection clear, coherent, and authentic?"""
        else:
            rubric_block = """
Score the answer from 0 to 100 on three dimensions, keeping your lenient, supportive baseline in mind:
1. Relevance  – does it reasonably address the core of the question?
2. Accuracy   – is the factual, domain, or procedural content generally correct (allow for minor slips)?
3. Clarity    – is the explanation understandable and well-intentioned?"""

        accent_norm = (target_accent or 'neutral').strip().lower()
        if accent_norm == 'agnostic':
            accent_instruction = (
                "- Accent-Agnostic mode is enabled: do NOT penalize for regional accent; "
                "score accent_score based purely on intelligibility and pacing, and identify the detected accent neutrally."
            )
        else:
            accent_instruction = (
                f"- Target accent preference: '{accent_norm}'. Identify the candidate's detected accent "
                '(e.g. "American English", "British English", "Indian English", "Neutral / Global English", etc.) '
                "and provide one concise phrase of accent feedback (e.g. \"Clear enunciation and neutral international cadence.\")."
            )

        prompt = f"""
You are a supportive, Senior-medium-strict interviewer and communication coach. 
Your goal is to evaluate the candidate's answer fairly, being lenient on minor nervousness or slight hesitations inherent to spoken voice interviews. Reward effort, practical depth, and logical reasoning.

Evaluate the candidate's answer to the following interview question.

Question: {safe_question}
Candidate's Answer: {safe_answer}
{rubric_block}

Also:
{accent_instruction}
- Provide an overall score (0-100) and one sentence of brief, encouraging professional feedback.

Return ONLY a JSON object with this exact structure:
{{
    "relevance_score": 85,
    "accuracy_score": 90,
    "clarity_score": 80,
    "accent_score": 88,
    "detected_accent": "Neutral / Global English",
    "accent_feedback": "Well-articulated with clear international intelligibility.",
    "overall_score": 86,
    "feedback": "Professional feedback here."
}}
"""
        try:
            res = self._chat_json(prompt)
            if 'accent_score' not in res:
                res['accent_score'] = res.get('clarity_score', 80)
            if 'detected_accent' not in res:
                res['detected_accent'] = "Neutral / Global English"
            if 'accent_feedback' not in res:
                res['accent_feedback'] = "Clear pronunciation and delivery."
            return res
        except Exception as e:
            print(f"Gemini Error (evaluate_answer): {e}")
            return {
                "relevance_score": 50,
                "accuracy_score": 50,
                "clarity_score": 50,
                "accent_score": 75,
                "detected_accent": "Neutral English",
                "accent_feedback": "Response recorded.",
                "overall_score": 50,
                "feedback": "Could not evaluate due to a timeout or error.",
            }

    def generate_next_question(self, interview, previous_answer=None, previous_score=None, question_type=None, iceberg_layer=None) -> str:
        """
        Generates the next interview question dynamically based on interview_type:
          - 'technical': 100% technical/domain
          - 'technical_psychometric': 70% technical + 30% tech-situational psychometric (Iceberg Competency Model)
          - 'psychometric': 100% behavioral & self-image (Iceberg Competency Model, no technical assessment)
        Enforces a conversational flow like two people speaking and strictly prevents duplicate questions.
        """
        jd_text = interview.job.description if interview.job else "No job description provided."
        resume_text = interview.resume_text if interview.resume_text else "No resume provided."

        # Fetch conversation history from database
        from ai_engine.models import Response
        history_responses = Response.objects.filter(interview=interview).order_by('question_index')
        history_items = []
        for r in history_responses:
            history_items.append(f"Interviewer: {r.question_text}")
            history_items.append(f"Candidate: {r.answer_text}")
        
        history_str = "\n".join(history_items)
        # Keep only the last ~6000 characters of history to avoid context window limits
        if len(history_str) > 6000:
            history_str = "...(earlier context omitted)...\n" + history_str[-6000:]

        if not history_str or history_str.strip() == "...(earlier context omitted)...\n":
            history_str = "(No conversation history yet. This is the start of the interview.)"

        # List of questions already generated to prevent duplication
        already_asked_questions = [q["text"] for q in (interview.question_bank or [])]
        already_asked_list = "\n".join([f"- {q}" for q in already_asked_questions])
        if not already_asked_list:
            already_asked_list = "(None)"

        mode = self.normalize_interview_type(getattr(interview, 'interview_type', 'technical'))
        if question_type is None:
            question_type, iceberg_layer = self.get_question_plan(
                mode,
                len(already_asked_questions),
                getattr(interview, 'num_questions', 5),
            )

        # Difficulty logic for evaluating candidate from beginner to professional
        if previous_score is None:
            difficulty_instruction = (
                "Start with a foundational (Beginner level) question focusing on a key skill, project, or experience "
                "from their resume to assess basic knowledge relevant to the Job Description."
            )
        elif previous_score > 85:
            difficulty_instruction = (
                "The candidate showed excellent proficiency. Ask an advanced (Professional/Senior level) "
                "question about a complex project, key decision, or core skill from their resume to challenge them."
            )
        elif previous_score > 60:
            difficulty_instruction = (
                "The candidate has a good grasp. Ask a solid (Intermediate level) question "
                "concerning a project, tool, responsibility, or achievement mentioned on their resume to explore their practical experience."
            )
        else:
            difficulty_instruction = (
                "The candidate struggled or was average. Ask a clear, direct question "
                "about a simpler skill or concept listed on their resume to re-verify their understanding."
            )

        if mode == 'psychometric':
            layer = iceberg_layer or self.ICEBERG_COMPETENCY_LAYERS[0]
            mode_instructions = f"""1. Act entirely as a warm, insightful behavioral interviewer / organizational psychologist having a natural 1-on-1 conversation. Use conversational phrasing like "I'm curious about...", "Tell me about a time...", or "How do you usually see yourself when...".
2. STRICT PSYCHOMETRIC MODE (ICEBERG COMPETENCY MODEL): Do NOT assess technical skills, coding, architecture, frameworks, or domain tools. Do NOT ask technical trivia or how-to-build questions.
3. Focus exclusively on the hidden layers below the waterline of the Iceberg Competency Model — specifically **{layer['label']}**: {layer['focus']}.
4. Center the question on behavior, **self-image**, personal values, emotional reactions, handling feedback/failure, or team dynamics.
5. Maintain a natural flow. If this is a follow-up, reflect briefly on what they shared and explore their deeper motivation or self-perception.
6. NEVER repeat any of the PROHIBITED QUESTIONS listed above.
7. Make the question sound completely unscripted. It must be spoken naturally and be no longer than 25 words.
8. Return ONLY the spoken text of the next question. Do not include any quotes, preamble, or metadata."""
        elif mode == 'technical_psychometric' and question_type == 'psychometric':
            layer = iceberg_layer or self.ICEBERG_COMPETENCY_LAYERS[0]
            mode_instructions = f"""1. Act entirely as a human engineering/hiring manager chatting casually. Use conversational phrasing like "So imagine...", "I'm curious how you'd handle...", or "Looking at how you work...".
2. STRICT HYBRID PSYCHOMETRIC SLICE (ICEBERG COMPETENCY MODEL): Ask a **technical-situational psychometric question** that tests the **{layer['label']}** layer ({layer['focus']}) inside a realistic work/engineering scenario — for example: "If you found a critical bug in a production branch right before release, how would you handle it?", owning a mistake, resolving a technical disagreement, or communicating a missed deadline.
3. Do NOT ask pure syntax/definition trivia here; focus on judgment, accountability, self-image, and behavior in a technical context.
4. Maintain a natural flow and pivot smoothly from the conversation so far.
5. NEVER repeat any of the PROHIBITED QUESTIONS listed above.
6. Make the question sound completely unscripted. It must be spoken naturally and be no longer than 25 words.
7. Return ONLY the spoken text of the next question. Do not include any quotes, preamble, or metadata."""
        else:
            mode_instructions = f"""1. Act entirely as a human hiring manager chatting casually. DO NOT sound like a robot or formal recruiter. Use conversational phrasing like "So I noticed...", "I was looking at your background and...", or "I'm curious about...".
2. {difficulty_instruction}
3. The interview questions must center heavily on the candidate's actual projects, skills, experiences, and achievements listed on their resume, matching them against the Job Description. Ask them to explain specific decisions, tools, methods, or processes they worked on.
4. STRICT RULE FOR NON-IT ROLES: First, evaluate if the Job Description (JD) is for a Non-IT role (e.g., HR, Sales, Marketing, Finance, Operations, Customer Service, Legal, Design, Admin, Management, etc.). If it is a Non-IT role, DO NOT ask any software engineering, coding, technical development, or IT questions. Strictly ask questions about the domain, functional skills, soft skills, processes, and core responsibilities explicitly mentioned in the JD and candidate's resume. For IT roles, ask relevant technical/development questions strictly matching the JD.
5. STRICT RULE - FOR NON-IT ROLES OUT-OF-JD RESPONSES: If the candidate's answer mentions technologies, tools, or topics outside of the Job Description (JD) requirements, DO NOT generate follow-up questions based on those out-of-JD responses. Pivot smoothly and steer the interview back to skills, topics, or projects relevant to the Job Description requirements.
6. Maintain a natural flow. If this is a follow-up, pivot naturally based on their last answer (provided it aligns with JD requirements). If they struggled or went off-topic, say "Let me switch gears..." and ask about a different project or skill required by the JD.
7. NEVER repeat any of the PROHIBITED QUESTIONS listed above.
8. Make the question sound completely unscripted. It must be spoken naturally and be no longer than 25 words.
9. Return ONLY the spoken text of the next question. Do not include any quotes, preamble, or metadata."""

        prompt = f"""
You are a Senior Recruiter / Hiring Manager conducting a live, voice-only, highly interactive and conversational 1-on-1 interview.
The interview must sound like a natural, friendly two-person conversation.

Job Description (JD):
{jd_text[:1200]}

Candidate's Resume:
{resume_text[:1200]}

Candidate Name:
{interview.candidate_name or "the candidate"}

Conversation History so far:
{history_str}

PROHIBITED QUESTIONS (You are forbidden from repeating, rephrasing, or asking these again):
{already_asked_list}

Instruction:
{mode_instructions}
"""
        try:
            return self._chat_text(prompt, temperature=0.85)
        except Exception as e:
            print(f"Gemini Error (generate_next_question): {e}")
            if question_type == 'psychometric':
                if mode == 'technical_psychometric':
                    return "If you discovered a critical bug in a production branch right before a release, how would you handle it and communicate with your team?"
                return "Tell me about a time you received tough feedback on your work — how did it affect how you saw your own strengths and next steps?"
            return "Can you tell me about a key project or achievement from your recent experience that best demonstrates your skills for this role?"

    def build_report_prompt(self, interview, responses_text: str, status_note: str = "") -> str:
        """Build the final report prompt tailored to the interview's mode."""
        mode = self.normalize_interview_type(getattr(interview, 'interview_type', 'technical'))
        jd_summary = interview.job.description[:500] if interview.job else ""

        if mode == 'psychometric':
            role_intro = (
                "You are an Organizational Psychologist and Senior Talent Assessor. Summarize this purely psychometric interview "
                "evaluating ONLY the Iceberg Competency Model dimensions: Self-Image, Motives, and Traits. "
                "Do NOT evaluate technical skills, coding, or problem-solving, and do NOT penalize the candidate for lack of technical details. "
                "Ensure overall_summary, strengths, and weaknesses specifically reflect Self-Image, Motives, and Traits."
            )
        elif mode == 'technical_psychometric':
            role_intro = (
                "You are a Senior Engineering Talent Lead. Summarize this hybrid Technical (70%) + Psychometric (30%, Iceberg Competency Model) interview. "
                "Evaluate BOTH the candidate's Technical Competence (technical knowledge and problem-solving) AND their Psychometric profile "
                "(Self-Image, Motives, and Traits in engineering/workplace scenarios)."
            )
        else:
            role_intro = "You are a Senior Talent Acquisition Lead. Summarize this technical interview."

        return f"""
{role_intro}
Job Description: {jd_summary}
Responses:
{responses_text}{status_note}

Provide:
1. Overall Score (0-100)
2. Overall Summary (brief 2-3 sentence overview of the performance)
3. Strengths
4. Weaknesses
5. Recommendation (Hire/Reject/Maybe)

Return ONLY a JSON object:
{{
    "overall_score": 85,
    "overall_summary": "A brief overview...",
    "strengths": "List strengths",
    "weaknesses": "List weaknesses",
    "recommendation": "Hire"
}}
"""

    @classmethod
    def compute_report_scores(cls, interview, responses, fallback_overall: float = 80.0) -> dict:
        """
        Compute mode-aware report scores from InterviewResponse records and question_bank.
          - technical: technical, communication, problem_solving, accent
          - psychometric: ONLY self_image, motives, traits (+ accent)
          - technical_psychometric: BOTH technical/problem_solving AND self_image, motives, traits (+ communication, accent)
        """
        mode = cls.normalize_interview_type(getattr(interview, 'interview_type', 'technical'))
        resp_list = list(responses)
        total_responses = len(resp_list)
        total_q = max(total_responses, getattr(interview, 'num_questions', 5) or 5)

        bank_map = {}
        for item in (getattr(interview, 'question_bank', None) or []):
            if isinstance(item, dict) and 'index' in item:
                bank_map[item['index']] = (
                    item.get('type'),
                    item.get('iceberg_layer'),
                )

        question_meta = {}
        for r in resp_list:
            q_idx = getattr(r, 'question_index', 0)
            b_type, b_layer = bank_map.get(q_idx, (None, None))
            if not b_type:
                b_type, layer_dict = cls.get_question_plan(mode, q_idx, total_q)
                b_layer = layer_dict['key'] if layer_dict else None
            elif b_type == 'psychometric' and not b_layer:
                _, layer_dict = cls.get_question_plan(mode, q_idx, total_q)
                b_layer = layer_dict['key'] if layer_dict else 'self_image'
            question_meta[q_idx] = {"type": b_type, "iceberg_layer": b_layer}

        if total_responses == 0:
            fb = round(fallback_overall or 0)
            if mode == 'psychometric':
                scores = {"self_image": fb, "motives": fb, "traits": fb, "accent": fb}
            elif mode == 'technical_psychometric':
                scores = {
                    "technical": fb,
                    "problem_solving": fb,
                    "self_image": fb,
                    "motives": fb,
                    "traits": fb,
                    "communication": fb,
                    "accent": fb,
                }
            else:
                scores = {"technical": fb, "communication": fb, "accent": fb, "problem_solving": fb}
            return {
                "interview_type": mode,
                "overall_score": fb,
                "scores": scores,
                "question_meta": question_meta,
                "avg_accent": fb,
            }

        def _resp_avg(r):
            return ((r.relevance_score or 0) + (r.accuracy_score or 0) + (r.clarity_score or 0)) / 3.0

        avg_clarity = sum(r.clarity_score or 0 for r in resp_list) / total_responses
        avg_accent = sum(r.accent_score or 0 for r in resp_list) / total_responses

        if mode == 'technical':
            avg_relevance = sum(r.relevance_score or 0 for r in resp_list) / total_responses
            avg_accuracy = sum(r.accuracy_score or 0 for r in resp_list) / total_responses
            overall = round((avg_accuracy + avg_clarity + avg_relevance + (avg_accent or avg_clarity)) / 4)
            return {
                "interview_type": mode,
                "overall_score": overall,
                "scores": {
                    "technical": round(avg_accuracy),
                    "communication": round(avg_clarity),
                    "accent": round(avg_accent),
                    "problem_solving": round(avg_relevance),
                },
                "question_meta": question_meta,
                "avg_accent": round(avg_accent),
            }

        tech_resps = [r for r in resp_list if question_meta[r.question_index]["type"] == 'technical']
        psych_resps = [r for r in resp_list if question_meta[r.question_index]["type"] == 'psychometric']

        psych_pool = psych_resps if psych_resps else resp_list
        psych_overall_avg = sum(_resp_avg(r) for r in psych_pool) / len(psych_pool)

        def _layer_score(layer_key):
            matched = [
                _resp_avg(r)
                for r in psych_pool
                if question_meta[r.question_index]["iceberg_layer"] == layer_key
            ]
            if matched:
                return sum(matched) / len(matched)
            return psych_overall_avg

        self_image_score = _layer_score('self_image')
        motives_score = _layer_score('motives')
        traits_score = _layer_score('traits')

        if mode == 'psychometric':
            overall = round((self_image_score + motives_score + traits_score) / 3)
            return {
                "interview_type": mode,
                "overall_score": overall,
                "scores": {
                    "self_image": round(self_image_score),
                    "motives": round(motives_score),
                    "traits": round(traits_score),
                    "accent": round(avg_accent),
                },
                "question_meta": question_meta,
                "avg_accent": round(avg_accent),
            }

        # Hybrid: technical_psychometric (70% technical, 30% psychometric)
        tech_pool = tech_resps if tech_resps else resp_list
        tech_accuracy = sum(r.accuracy_score or 0 for r in tech_pool) / len(tech_pool)
        tech_relevance = sum(r.relevance_score or 0 for r in tech_pool) / len(tech_pool)
        tech_clarity = sum(r.clarity_score or 0 for r in tech_pool) / len(tech_pool)
        tech_avg = (tech_accuracy + tech_relevance + tech_clarity) / 3.0
        psych_avg = (self_image_score + motives_score + traits_score) / 3.0
        overall = round((tech_avg * 0.7) + (psych_avg * 0.3))

        return {
            "interview_type": mode,
            "overall_score": overall,
            "scores": {
                "technical": round(tech_accuracy),
                "problem_solving": round(tech_relevance),
                "self_image": round(self_image_score),
                "motives": round(motives_score),
                "traits": round(traits_score),
                "communication": round(avg_clarity),
                "accent": round(avg_accent),
            },
            "question_meta": question_meta,
            "avg_accent": round(avg_accent),
        }



# Backwards-compatible aliases so existing imports keep working
GeminiExtractionService = GeminiAIService
GroqAIService = GeminiAIService
