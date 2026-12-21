from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone
from datetime import timedelta, datetime
from ai_engine.models import Job
from ai_engine.models import Interview
from ai_engine.utils.notifications_utils import send_html_email
from ai_engine.models import Notification
import uuid
import secrets
import string
import requests
from django.core.cache import cache
from django.conf import settings
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from rest_framework_simplejwt.tokens import RefreshToken

from rest_framework.pagination import PageNumberPagination

class StandardResultsSetPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100

def get_usd_to_inr_rate():
    rate = cache.get('usd_to_inr_rate')
    if rate is None:
        try:
            response = requests.get('https://api.exchangerate-api.com/v4/latest/USD', timeout=5)
            data = response.json()
            rate = data.get('rates', {}).get('INR', 96.0)
            cache.set('usd_to_inr_rate', rate, 60*60*12)
        except Exception as e:
            print(f"Failed to fetch live exchange rate: {e}")
            rate = 96.0
    return rate

User = get_user_model()

class InviteCandidateView(APIView):
    permission_classes = [IsAuthenticated] # Assuming Recruiter

    def post(self, request):
        email = request.data.get('email')
        job_id = request.data.get('job_id')
        job_title = request.data.get('job_title') # Support for extracted jobs
        resume_text = request.data.get('resume_text', '') # Fetch resume text from request
        candidate_name = request.data.get('name', '') # Capture candidate name sent by UI

        if not email:
            return Response({"error": "Email is required"}, status=status.HTTP_400_BAD_REQUEST)

        # Handle job creation if job_id is not provided
        if not job_id:
            if not job_title:
                return Response({"error": "Job ID or Job Title is required"}, status=status.HTTP_400_BAD_REQUEST)
            job, _ = Job.objects.get_or_create(
                title=job_title, 
                recruiter=request.user,
                defaults={'description': f"Auto-generated job for {job_title}"}
            )
        else:
            try:
                job = Job.objects.get(id=job_id, recruiter=request.user)
            except Job.DoesNotExist:
                return Response({"error": "Job not found or unauthorized"}, status=status.HTTP_404_NOT_FOUND)

        user, created = User.objects.get_or_create(email=email, defaults={'role': 'candidate'})

        if not created and user.role == 'recruiter':
            return Response({"error": "This email belongs to an existing recruiter and cannot be invited as a candidate."}, status=status.HTTP_400_BAD_REQUEST)

        # Always generate a fresh temp password on every invite
        # so the candidate always receives working credentials in their email
        alphabet = string.ascii_letters + string.digits
        temp_password = ''.join(secrets.choice(alphabet) for _ in range(12))
        user.set_password(temp_password)
        user.is_first_login = True
        user.role = 'candidate'
        user.is_active = True
        user.save()

        # Create Interview Session
        session_token = str(uuid.uuid4())
        # Link 1: time-bound candidate interview link
        invite_link = f"{settings.FRONTEND_URL}/interview/{session_token}"
        # Link 2: permanent recruiter tracking link
        tracking_link = f"{settings.FRONTEND_URL}/recruiter/interviews/{session_token}/track"

        ats_score = request.data.get('ats_score')
        skills = request.data.get('skills', [])
        highlights = request.data.get('highlights', [])
        question_count = int(request.data.get('questionCount', 5))
        start_date = request.data.get('start_date')
        start_time = request.data.get('start_time')

        from ai_engine.services.groq_service import GeminiAIService
        raw_interview_type = request.data.get('interview_type', 'technical')
        interview_type = GeminiAIService.normalize_interview_type(raw_interview_type)
        config_data = request.data.get('config') if isinstance(request.data.get('config'), dict) else {}
        target_accent = (
            request.data.get('target_accent')
            or config_data.get('target_accent')
            or getattr(job, 'target_accent', None)
            or 'neutral'
        )

        interview = Interview.objects.create(
            job=job,
            candidate=user,
            session_token=session_token,
            link1=invite_link,
            link2=tracking_link,
            link1_expiry=timezone.now() + timedelta(hours=settings.SESSION_LINK_EXPIRY_HOURS),
            resume_text=resume_text,
            skills=skills,
            highlights=highlights,
            num_questions=question_count,
            interview_type=interview_type,
            start_date=start_date,
            start_time=start_time,
            ats_score=ats_score,
            target_accent=target_accent
        )

        # Store candidate name in the normalised CandidateProfile table
        if candidate_name:
            from ai_engine.models import CandidateProfile
            profile, _ = CandidateProfile.objects.get_or_create(user=user)
            if not profile.full_name:
                profile.full_name = candidate_name
                profile.save()

        # Send Email with credentials and both links
        context = {
            'job_title': job.title,
            'email': user.email,
            'invite_link': invite_link,
            'tracking_link': tracking_link,
        }
        send_html_email("Interview Invitation", "emails/invite_email.html", context, [user.email])

        # Create In-App Notifications
        try:
            Notification.objects.create(
                user=request.user,
                title="Candidate Account Created",
                detail=f"Candidate account created for {user.email}.",
                notification_type="candidate_invited"
            )
            Notification.objects.create(
                user=request.user,
                title="Invitation Email Sent",
                detail=f"Interview invitation email successfully sent to {user.email} for the {job.title} role.",
                notification_type="email_sent"
            )
        except Exception as e:
            print(f"[NOTIFICATION ERROR] Failed to create candidate invitation notification: {e}")

        return Response({
            "message": "Candidate invited successfully",
            "interview_id": str(interview.id),
            "session_token": session_token,
            "invite_link": invite_link,
            "tracking_link": tracking_link,
        }, status=status.HTTP_201_CREATED)

class CandidateDeleteView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        email = request.GET.get('email')
        if not email:
            return Response({"error": "Email is required"}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Delete from local Storage and Screening model
        from ai_engine.models.interviews_models import Screening
        from django.core.files.storage import default_storage
        try:
            screenings = Screening.objects.filter(candidate_email=email)
            for screening in screenings:
                def get_path(url):
                    if not url: return None
                    parts = url.split(settings.MEDIA_URL) if hasattr(settings, 'MEDIA_URL') and settings.MEDIA_URL in url else url.split('/media/')
                    return parts[1] if len(parts) > 1 else url

                for url in [screening.resume_url, screening.jd_url, screening.report_url]:
                    path = get_path(url)
                    if path and default_storage.exists(path):
                        default_storage.delete(path)
                
            screenings.delete()
        except Exception as e:
            print(f"Error deleting from local DB/Storage: {e}")

        # 2. Delete from Postgres User table (Cascades to Profiles, Interviews, Reports, etc.)
        from django.contrib.auth import get_user_model
        User = get_user_model()
        
        try:
            # We enforce role='candidate' so recruiter doesn't accidentally delete another recruiter
            users = User.objects.filter(email=email, role='candidate')
            for user in users:
                user.delete()
        except Exception as e:
            print(f"Error deleting user from Postgres: {e}")
            return Response({"error": "Failed to delete candidate data from database."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response(status=status.HTTP_204_NO_CONTENT)

import threading
from django.core.cache import cache

def finalize_abandoned(interview_id):
    try:
        from ai_engine.models import Interview
        if cache.get(f"abandon_pending_{interview_id}"):
            interview = Interview.objects.get(id=interview_id)
            if interview.status == 'in_progress':
                interview.status = 'malpractice'
                interview.save()
                generate_interview_report(interview)
    except Exception as e:
        print(f"Error in finalize_abandoned: {e}")

class AbandonSessionView(APIView):
    permission_classes = [AllowAny]
    def post(self, request):
        token = request.data.get('token')
        if token:
            try:
                from ai_engine.models import Interview
                interview = Interview.objects.get(session_token=token)
                cache.set(f"abandon_pending_{interview.id}", True, 15)
                threading.Timer(10.0, finalize_abandoned, args=[interview.id]).start()
            except Interview.DoesNotExist:
                pass
        return Response(status=status.HTTP_200_OK)

class ValidateSessionView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, token):
        try:
            interview = Interview.objects.get(session_token=token)
            
            # Check Expiry & Start Window
            if interview.start_date and interview.start_time:
                from datetime import timezone as dt_timezone, timedelta
                # IST is UTC+5:30
                tz = dt_timezone(timedelta(hours=5, minutes=30))
                start_dt = datetime.combine(interview.start_date, interview.start_time).replace(tzinfo=tz)
                now = timezone.now()
                
                if now < start_dt:
                    formatted_dt = start_dt.strftime('%B %d, %Y at %I:%M %p')
                    return Response({"error": f"This interview is scheduled for {formatted_dt}. Please use the link at the scheduled time."}, status=status.HTTP_403_FORBIDDEN)
                
                if now > start_dt + timedelta(hours=24):
                    return Response({"error": "This interview link has expired. The 24-hour window has passed."}, status=status.HTTP_403_FORBIDDEN)
            else:
                # Fallback to old expiry logic if start_date/time not used
                if interview.link1_expiry and interview.link1_expiry < timezone.now():
                    return Response({"error": "Session link has expired"}, status=status.HTTP_403_FORBIDDEN)
            
            # Block retests for completed or malpractice/terminated sessions
            if interview.status in ['completed', 'malpractice', 'shortlisted', 'rejected']:
                return Response({"error": "This interview link has already been used and is no longer valid."}, status=status.HTTP_403_FORBIDDEN)
            
            # If the session is currently in progress, only allow joining if it's a page refresh (same tab)
            if interview.status == 'in_progress':
                is_refresh = request.GET.get('is_refresh') == 'true'
                if not is_refresh:
                    return Response({"error": "This interview session is already active or was abandoned. You cannot rejoin it from a new window."}, status=status.HTTP_403_FORBIDDEN)
                else:
                    from django.core.cache import cache
                    cache.delete(f"abandon_pending_{interview.id}")
            
            # Try to extract name if not already set
            if not interview.candidate_name and interview.resume_text:
                try:
                    from ai_engine.services.groq_service import GeminiAIService
                    ai_service = GeminiAIService()
                    jd_text = interview.job.description if interview.job else ""
                    screening_data = ai_service.process_screening(jd_text, interview.resume_text)
                    extracted_name = screening_data.get('candidate_details', {}).get('name')
                    if extracted_name and extracted_name != "N/A":
                        interview.candidate_name = extracted_name
                        interview.save()
                except Exception as e:
                    print(f"Name extraction error in validate session: {e}")

            refresh = RefreshToken.for_user(interview.candidate)
            return Response({
                "valid": True,
                "candidate_name": interview.candidate_name or interview.candidate.email,
                "job_title": interview.job.title,
                "status": interview.status,
                "interview_id": str(interview.id),
                "recruiter_name": interview.job.recruiter.email,
                "access_token": str(refresh.access_token),
                "target_accent": getattr(interview, 'target_accent', 'neutral') or 'neutral'
            }, status=status.HTTP_200_OK)

            
        except Interview.DoesNotExist:
            return Response({"error": "Invalid session token"}, status=status.HTTP_404_NOT_FOUND)

from ai_engine.services.groq_service import GeminiAIService
from ai_engine.models import Interview, Response as InterviewResponse

class StartInterviewView(APIView):
    permission_classes = [AllowAny] # Session token provides security

    def post(self, request):
        token = request.data.get('token')
        if not token:
            return Response({"error": "Session token required"}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            interview = Interview.objects.get(session_token=token)
            
            # Create In-App Notification: Interview Started (on transition from pending)
            if interview.status == 'pending':
                try:
                    Notification.objects.create(
                        user=interview.job.recruiter,
                        title="Interview Started",
                        detail=f"{interview.candidate_name or interview.candidate.email} has started the live interview session for {interview.job.title}.",
                        notification_type="interview_started"
                    )
                except Exception as e:
                    print(f"[NOTIFICATION ERROR] Failed to create interview started notification: {e}")

            ai_service = GeminiAIService()

            # 1. Extract candidate name from resume if not already set
            if not interview.candidate_name and interview.resume_text:
                jd_text = interview.job.description if interview.job else ""
                screening_data = ai_service.process_screening(jd_text, interview.resume_text)
                candidate_info = screening_data.get('candidate_details', {})
                extracted_name = candidate_info.get('name')
                if extracted_name and extracted_name != "N/A":
                    interview.candidate_name = extracted_name
                    interview.save()

            # 2. Generate first question if bank is empty
            if not interview.question_bank:
                q_type, iceberg_layer = ai_service.get_question_plan(
                    interview.interview_type,
                    0,
                    interview.num_questions,
                )
                first_q = ai_service.generate_next_question(
                    interview,
                    question_type=q_type,
                    iceberg_layer=iceberg_layer,
                )
                interview.question_bank = [{
                    "text": first_q,
                    "index": 0,
                    "type": q_type,
                    "iceberg_layer": iceberg_layer["key"] if iceberg_layer else None,
                }]
                interview.status = 'in_progress'
                interview.save()
                
                # Broadcast first question to live monitoring
                channel_layer = get_channel_layer()
                async_to_sync(channel_layer.group_send)(
                    f'interview_{interview.session_token}',
                    {
                        'type': 'question_event',
                        'question_index': 0,
                        'question_text': first_q
                    }
                )
            
            # 3. Fetch existing responses if any to support page reloads
            existing_responses = InterviewResponse.objects.filter(interview=interview).order_by('question_index')
            answers_dict = {str(r.question_index): r.answer_text for r in existing_responses}

            return Response({
                "questions": interview.question_bank,
                "answers": answers_dict,
                "candidate_name": interview.candidate_name or interview.candidate.email,
                "job_title": interview.job.title,
                "status": interview.status,
                "num_questions": interview.num_questions
            }, status=status.HTTP_200_OK)

        except Interview.DoesNotExist:
            return Response({"error": "Invalid session token"}, status=status.HTTP_404_NOT_FOUND)


def generate_interview_report(interview):
    try:
        from ai_engine.models import Report
        from ai_engine.services.groq_service import GeminiAIService
        
        ai_service = GeminiAIService()
        responses = list(InterviewResponse.objects.filter(interview=interview).order_by('question_index'))
        score_summary = ai_service.compute_report_scores(interview, responses, fallback_overall=0)
        q_meta = score_summary.get("question_meta", {})

        status_note = ""
        if interview.status == 'malpractice':
            status_note = "\nCRITICAL NOTE: This interview was TERMINATED EARLY due to suspected malpractice (e.g. cheating, tab switching, multiple people). You must give an overall score of 0, and strongly recommend 'Reject'."
            
        if not responses and interview.status == 'malpractice':
            responses_text = "No responses provided (Interview terminated early)."
        else:
            lines = []
            for r in responses:
                meta = q_meta.get(r.question_index, {})
                q_type = meta.get("type", "technical")
                layer = meta.get("iceberg_layer")
                tag = f"PSYCHOMETRIC - {layer.replace('_', ' ').title()}" if (q_type == 'psychometric' and layer) else q_type.upper()
                total_r = (r.relevance_score or 0) + (r.accuracy_score or 0) + (r.clarity_score or 0)
                lines.append(f"[{tag}] Q: {r.question_text}\nA: {r.answer_text}\nScore: {total_r}/300")
            responses_text = "\n".join(lines)
        
        report_prompt = ai_service.build_report_prompt(
            interview,
            responses_text=responses_text,
            status_note=status_note,
        )
        report_data = ai_service._chat_json(report_prompt)

        accent_scores = [r.accent_score for r in responses if r.accent_score is not None]
        avg_accent_score = round(sum(accent_scores) / len(accent_scores)) if accent_scores else None
        detected_accents = [r.detected_accent for r in responses if r.detected_accent]
        primary_accent = max(set(detected_accents), key=detected_accents.count) if detected_accents else None
        accent_feedbacks = [r.accent_feedback for r in responses if r.accent_feedback]
        accent_summary = accent_feedbacks[-1] if accent_feedbacks else ""

        report_obj = Report.objects.create(
            interview=interview,
            overall_score=report_data.get('overall_score', 0),
            overall_summary=report_data.get('overall_summary', 'No summary generated.'),
            strengths=report_data.get('strengths', ''),
            weaknesses=report_data.get('weaknesses', ''),
            recommendation=report_data.get('recommendation', 'Reject'),
            accent_score=avg_accent_score,
            detected_accent=primary_accent,
            accent_summary=accent_summary,
            is_visible_to_candidate=True
        )

        try:
            from ai_engine.services.local_storage_service import local_storage_service
            import uuid as _uuid
            candidate_email = interview.candidate.email
            unique_id = str(_uuid.uuid4())
            report_remote_path = f"reports/{unique_id}_{interview.id}_report.json"

            all_responses = InterviewResponse.objects.filter(interview=interview).order_by('question_index')
            supabase_report_payload = {
                "interview_id": str(interview.id),
                "interview_type": score_summary["interview_type"],
                "candidate_name": interview.candidate_name or candidate_email,
                "candidate_email": candidate_email,
                "job_title": interview.job.title if interview.job else "",
                "overall_score": report_data.get('overall_score'),
                "scores": score_summary["scores"],
                "overall_summary": report_data.get('overall_summary'),
                "strengths": report_data.get('strengths'),
                "weaknesses": report_data.get('weaknesses'),
                "recommendation": report_data.get('recommendation'),
                "status": interview.status,
                "responses": [
                    {
                        "question_index": r.question_index,
                        "question": r.question_text,
                        "answer": r.answer_text,
                        "relevance_score": r.relevance_score,
                        "accuracy_score": r.accuracy_score,
                        "clarity_score": r.clarity_score,
                    }
                    for r in all_responses
                ]
            }

            report_url = local_storage_service.upload_json_report(
                supabase_report_payload,
                report_remote_path
            )

            local_storage_service.update_screening_with_report(candidate_email, report_url)
            report_obj.pdf_s3_url = report_url
            report_obj.save()
            print(f"Report uploaded to Supabase: {report_url}")
        except Exception as supabase_err:
            print(f"Supabase report upload failed: {supabase_err}")
    except Exception as e:
        print(f"Error generating report: {e}")

class SubmitAnswerView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        interview_id = request.data.get('interview_id')
        question_text = request.data.get('question_text')
        answer_text = request.data.get('answer_text')
        question_index = request.data.get('question_index', 0)
        token = request.data.get('token')
        force_finish = request.data.get('force_finish', False)

        try:
            if token:
                interview = Interview.objects.get(session_token=token)
            else:
                if request.user and request.user.is_authenticated:
                    interview = Interview.objects.get(id=interview_id, candidate=request.user)
                else:
                    return Response({"error": "Session token or authentication required"}, status=status.HTTP_401_UNAUTHORIZED)
            
            ai_service = GeminiAIService()

            import concurrent.futures

            next_index = question_index + 1
            evaluation = {}
            next_q_text = None

            curr_q_type, curr_iceberg_layer = ai_service.get_question_plan(
                interview.interview_type,
                question_index,
                interview.num_questions,
            )
            next_q_type, next_iceberg_layer = ai_service.get_question_plan(
                interview.interview_type,
                next_index,
                interview.num_questions,
            )
            target_accent = (
                getattr(interview, 'target_accent', None)
                or (getattr(interview.job, 'target_accent', None) if getattr(interview, 'job', None) else None)
                or 'neutral'
            )

            # Run evaluation and next question generation concurrently to save time
            with concurrent.futures.ThreadPoolExecutor() as executor:
                future_eval = executor.submit(
                    ai_service.evaluate_answer,
                    question_text,
                    answer_text,
                    question_type=curr_q_type,
                    iceberg_layer=curr_iceberg_layer,
                    target_accent=target_accent,
                )
                
                # We only need a next question if we are not at the end of the interview
                future_next_q = None
                if next_index < interview.num_questions and not force_finish:
                    future_next_q = executor.submit(
                        ai_service.generate_next_question, 
                        interview, 
                        previous_answer=answer_text, 
                        previous_score=None, # Pass None for now since evaluation is running in parallel
                        question_type=next_q_type,
                        iceberg_layer=next_iceberg_layer,
                    )
                
                try:
                    evaluation = future_eval.result(timeout=15)
                except Exception as e:
                    print(f"Error in evaluate_answer thread: {e}")
                    evaluation = {
                        "relevance_score": 50,
                        "accuracy_score": 50,
                        "clarity_score": 50,
                        "accent_score": 75,
                        "detected_accent": "Neutral English",
                        "accent_feedback": "Speech recorded.",
                        "overall_score": 50,
                        "feedback": "Could not evaluate due to a timeout or error."
                    }

                if future_next_q:
                    try:
                        next_q_text = future_next_q.result(timeout=15)
                    except Exception as e:
                        print(f"Error in generate_next_question thread: {e}")
                        next_q_text = "Can you elaborate on your experience related to the job description?"
            
            # 2. Save Response
            InterviewResponse.objects.create(
                interview=interview,
                question_index=question_index,
                question_text=question_text,
                answer_text=answer_text,
                relevance_score=evaluation.get('relevance_score'),
                accuracy_score=evaluation.get('accuracy_score'),
                clarity_score=evaluation.get('clarity_score'),
                accent_score=evaluation.get('accent_score'),
                detected_accent=evaluation.get('detected_accent'),
                accent_feedback=evaluation.get('accent_feedback')
            )

            # Broadcast Answer to Live Monitoring
            channel_layer = get_channel_layer()
            room_group_name = f'interview_{interview.session_token}'
            
            async_to_sync(channel_layer.group_send)(
                room_group_name,
                {
                    'type': 'answer_event',
                    'question_index': question_index,
                    'question_text': question_text,
                    'answer_text': answer_text,
                    'evaluation': evaluation
                }
            )

            # 3. Handle next question or completion
            if next_index < interview.num_questions and not force_finish:
                # Update question bank
                interview.question_bank.append({
                    "text": next_q_text,
                    "index": next_index,
                    "type": next_q_type,
                    "iceberg_layer": next_iceberg_layer["key"] if next_iceberg_layer else None,
                })
                interview.save()
                
                # Broadcast Next Question to Live Monitoring
                async_to_sync(channel_layer.group_send)(
                    room_group_name,
                    {
                        'type': 'question_event',
                        'question_index': next_index,
                        'question_text': next_q_text
                    }
                )

                return Response({
                    "next_question": next_q_text,
                    "index": next_index,
                    "evaluation": evaluation,
                    "is_complete": False
                }, status=status.HTTP_200_OK)
            else:
                interview.status = 'completed'
                interview.save()
                
                # Broadcast End Session
                async_to_sync(channel_layer.group_send)(
                    room_group_name,
                    {
                        'type': 'end_session_event',
                        'message': 'Session completed.'
                    }
                )

                # Generate Final Report asynchronously after transaction commits
                import threading
                from django.db import transaction
                transaction.on_commit(lambda: threading.Thread(target=generate_interview_report, args=[interview]).start())

                # Create In-App Notification: Interview Completed
                try:
                    from ai_engine.models import Report
                    score = 0
                    try:
                        report = Report.objects.get(interview=interview)
                        score = int(report.overall_score or 0)
                    except Report.DoesNotExist:
                        pass
                    
                    Notification.objects.create(
                        user=interview.job.recruiter,
                        title="AI Interview Completed",
                        detail=f"{interview.candidate_name or interview.candidate.email} completed the {interview.job.title} interview. Score: {score}%",
                        notification_type="interview_completed"
                    )
                except Exception as e:
                    print(f"[NOTIFICATION ERROR] Failed to create interview completed notification: {e}")

                return Response({
                    "is_complete": True,
                    "evaluation": evaluation,
                    "interview_id": str(interview.id),
                    "message": "Interview completed successfully"
                }, status=status.HTTP_200_OK)

        except Interview.DoesNotExist:
            return Response({"error": "Interview not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            print(f"SubmitAnswerView general error: {e}")
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class GetResultsView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        interview_id = request.query_params.get('interview_id')
        token = request.query_params.get('token')
        user = request.user
        
        try:
            if token:
                interview = Interview.objects.get(session_token=token)
            elif interview_id:
                if user and user.is_authenticated and user.role == 'recruiter':
                    interview = Interview.objects.get(id=interview_id, job__recruiter=user)
                elif user and user.is_authenticated:
                    interview = Interview.objects.get(id=interview_id, candidate=user)
                else:
                    return Response({"error": "Authentication or session token required"}, status=status.HTTP_401_UNAUTHORIZED)
            else:
                if user and user.is_authenticated:
                    if user.role == 'recruiter':
                        interview = Interview.objects.filter(job__recruiter=user, status='completed').latest('created_at')
                    else:
                        interview = Interview.objects.filter(candidate=user, status='completed').latest('created_at')
                else:
                    return Response({"error": "Authentication required"}, status=status.HTTP_401_UNAUTHORIZED)
        except Interview.DoesNotExist:
            return Response({"error": "Interview not found"}, status=status.HTTP_404_NOT_FOUND)

        # Fetch Q&A responses
        responses = InterviewResponse.objects.filter(interview=interview).order_by('question_index')
        qa_list = [
            {
                "question": r.question_text,
                "answer": r.answer_text,
                "relevance_score": r.relevance_score,
                "accuracy_score": r.accuracy_score,
                "clarity_score": r.clarity_score,
                "accent_score": r.accent_score,
                "detected_accent": r.detected_accent,
                "accent_feedback": r.accent_feedback,
            }
            for r in responses
        ]

        # Fetch the AI-generated report
        report_data = {}
        try:
            report = interview.report
            report_data = {
                "overall_score": report.overall_score,
                "overall_summary": report.overall_summary,
                "strengths": report.strengths,
                "weaknesses": report.weaknesses,
                "recommendation": report.recommendation,
            }
        except Exception:
            pass

        return Response({
            "interview_id": str(interview.id),
            "candidate_name": interview.candidate_name or interview.candidate.email,
            "candidate_email": interview.candidate.email,
            "job_title": interview.job.title if interview.job else "",
            "status": interview.status,
            "skills": interview.skills,
            "highlights": interview.highlights,
            "created_at": interview.created_at,
            "ats_score": interview.ats_score,
            "responses": qa_list,
            **report_data,
        }, status=status.HTTP_200_OK)


from rest_framework import viewsets, serializers
from rest_framework.pagination import PageNumberPagination

class StandardResultsSetPagination(PageNumberPagination):
    page_size = 4
    page_size_query_param = 'page_size'
    max_page_size = 100

class InterviewSerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True)
    job_title = serializers.CharField(source='job.title', read_only=True)
    candidate_email = serializers.CharField(source='candidate.email', read_only=True)
    # candidate_name is a property on Interview — resolved from CandidateProfile
    candidate_name = serializers.SerializerMethodField()

    def get_candidate_name(self, obj):
        return obj.candidate_name  # calls the @property

    class Meta:
        model = Interview
        fields = ['id', 'job_title', 'candidate_email', 'candidate_name', 'status', 'interview_type', 'created_at', 'link1_expiry', 'skills', 'highlights', 'resume_text', 'ats_score']
        read_only_fields = ['id', 'job_title', 'candidate_email', 'candidate_name', 'created_at', 'link1_expiry']

class InterviewViewSet(viewsets.ModelViewSet):
    serializer_class = InterviewSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        user = self.request.user
        qs = Interview.objects.none()
        
        if user.role == 'recruiter':
            qs = Interview.objects.filter(job__recruiter=user)
        elif user.role == 'candidate':
            qs = Interview.objects.filter(candidate=user)
            
        pipeline_tab = self.request.query_params.get('pipeline_tab')
        if pipeline_tab == 'scheduled_live':
            qs = qs.filter(status__in=['pending', 'in_progress'])
        elif pipeline_tab == 'completed':
            qs = qs.filter(status='completed')
        elif pipeline_tab == 'all':
            qs = qs.exclude(status='rejected')
            
        return qs.order_by('-created_at')

class PipelineStatsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        if user.role != 'recruiter':
            return Response({"error": "Unauthorized"}, status=403)
            
        qs = Interview.objects.filter(job__recruiter=user)
        return Response({
            "all": qs.exclude(status='rejected').count(),
            "scheduled_live": qs.filter(status__in=['pending', 'in_progress']).count(),
            "completed": qs.filter(status='completed').count(),
        })

class SubmitReviewView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        from ai_engine.models import CandidateReview
        interview_id = request.data.get('interview_id')
        token = request.data.get('token')

        if not interview_id and not token:
            return Response({"error": "interview_id or token is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            if token:
                interview = Interview.objects.get(session_token=token)
            else:
                if request.user and request.user.is_authenticated:
                    interview = Interview.objects.get(id=interview_id, candidate=request.user)
                else:
                    return Response({"error": "Authentication or token required"}, status=status.HTTP_401_UNAUTHORIZED)
        except Interview.DoesNotExist:
            return Response({"error": "Interview not found"}, status=status.HTTP_404_NOT_FOUND)

        # candidate_email is no longer stored — resolved from interview.candidate FK
        review, _ = CandidateReview.objects.update_or_create(
            interview=interview,
            defaults={
                'overall_experience':  request.data.get('overall_experience'),
                'ai_clarity':          request.data.get('ai_clarity'),
                'ease_of_use':         request.data.get('ease_of_use'),
                'technical_stability': request.data.get('technical_stability'),
                'comment':             request.data.get('comment', ''),
            }
        )
        return Response({"message": "Review submitted successfully"}, status=status.HTTP_201_CREATED)


class DashboardStatsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        if user.role != 'recruiter':
            return Response({"error": "Only recruiters can view dashboard statistics."}, status=status.HTTP_403_FORBIDDEN)
        
        # 1. Total Jobs
        total_jobs = Job.objects.filter(recruiter=user).count()

        # 2. Total Candidates / Interviews
        total_candidates = Interview.objects.filter(job__recruiter=user).count()

        # 3. Active Interviews
        active_interviews = Interview.objects.filter(
            job__recruiter=user, 
            status__in=['in_progress', 'scheduled', 'pending']
        ).count()

        # 4. Recent Activity
        recent_interviews = Interview.objects.filter(job__recruiter=user).order_by('-created_at')[:10]
        
        activities = []
        for interview in recent_interviews:
            has_report = hasattr(interview, 'report')
            name = interview.candidate_name or interview.candidate.email
            
            # Map status/type
            if interview.status == 'completed':
                score_str = f" scored {round(interview.report.overall_score)}%" if (has_report and interview.report.overall_score) else ""
                desc = f"{name}{score_str} for the {interview.job.title} role."
                title = "AI Interview Completed"
                icon = "check_circle"
                icon_color = "text-emerald-600"
                icon_bg = "bg-emerald-50"
            elif interview.status == 'in_progress':
                desc = f"{name} is currently taking the interview for {interview.job.title}."
                title = "Interview Started"
                icon = "video_chat"
                icon_color = "text-violet-600"
                icon_bg = "bg-violet-50"
            elif interview.status == 'malpractice':
                desc = f"System warning: malpractice suspected for candidate {name}."
                title = "System Warning"
                icon = "warning"
                icon_color = "text-amber-600"
                icon_bg = "bg-amber-50"
            else:
                desc = f"Interview invite link generated and email sent to {name}."
                title = "Interview Invited"
                icon = "mail"
                icon_color = "text-blue-600"
                icon_bg = "bg-blue-50"

            # Dynamic time display helper
            diff = timezone.now() - interview.created_at
            if diff.days == 0:
                if diff.seconds < 3600:
                    time_str = f"{max(1, diff.seconds // 60)} minutes ago"
                else:
                    time_str = f"{diff.seconds // 3600} hours ago"
            elif diff.days == 1:
                time_str = "Yesterday"
            else:
                time_str = f"{diff.days} days ago"

            activities.append({
                "title": title,
                "detail": desc,
                "time": time_str,
                "icon": icon,
                "iconColor": icon_color,
                "iconBg": icon_bg
            })

        # Calculate AI Tokens & Estimated Cost (Assumption-based)
        total_text_chars = 0
        total_audio_chars = 0
        
        all_interviews = Interview.objects.filter(job__recruiter=user).prefetch_related('responses')
        for inv in all_interviews:
            if inv.resume_text:
                total_text_chars += len(inv.resume_text)
            if inv.job and inv.job.description:
                total_text_chars += len(inv.job.description)
                
            for r in inv.responses.all():
                if r.question_text:
                    total_text_chars += len(r.question_text)
                if r.answer_text:
                    total_text_chars += len(r.answer_text)
                    total_audio_chars += len(r.answer_text)
                    
        # Assumptions:
        # 1 Token ≈ 4 characters
        # 1 Second of STT audio ≈ 15 characters of transcribed text
        # Llama 3 70B Cost ≈ $0.70 per 1M tokens = $0.0000007 per token
        # Whisper STT Cost ≈ $0.006 per minute = $0.0001 per second
        
        usd_to_inr_rate = get_usd_to_inr_rate()
        
        total_reasoning_tokens = total_text_chars // 4
        total_stt_seconds = total_audio_chars // 15
        
        cost_reasoning_usd = total_reasoning_tokens * 0.0000007
        cost_stt_usd = total_stt_seconds * 0.0001
        
        total_cost_usd = cost_reasoning_usd + cost_stt_usd
        total_cost_inr = round(total_cost_usd * usd_to_inr_rate, 2)

        return Response({
            "total_jobs": total_jobs,
            "total_candidates": total_candidates,
            "active_interviews": active_interviews,
            "activities": activities,
            "ai_usage": {
                "reasoning_tokens": total_reasoning_tokens,
                "stt_seconds": total_stt_seconds,
                "estimated_cost_inr": total_cost_inr
            }
        }, status=status.HTTP_200_OK)


class ReportsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk=None):
        user = request.user
        if user.role != 'recruiter':
            return Response({"error": "Only recruiters can view reports."}, status=status.HTTP_403_FORBIDDEN)
        
        from ai_engine.models import Report

        if pk:
            try:
                try:
                    # First try to fetch by UUID (Report's native uuid)
                    report = Report.objects.select_related('interview', 'interview__job', 'interview__candidate').get(
                        uuid=pk, 
                        interview__job__recruiter=user
                    )
                except Report.DoesNotExist:
                    try:
                        # Fallback to interview ID
                        report = Report.objects.select_related('interview', 'interview__job', 'interview__candidate').get(
                            interview_id=pk, 
                            interview__job__recruiter=user
                        )
                    except (Report.DoesNotExist, ValueError):
                        # Fallback to report ID
                        report = Report.objects.select_related('interview', 'interview__job', 'interview__candidate').get(
                            id=pk, 
                            interview__job__recruiter=user
                        )
                
                from ai_engine.services.groq_service import GeminiAIService
                responses = list(InterviewResponse.objects.filter(interview=report.interview).order_by('question_index'))
                score_summary = GeminiAIService.compute_report_scores(
                    report.interview,
                    responses,
                    fallback_overall=report.overall_score or 80.0,
                )
                q_meta = score_summary.get("question_meta", {})

                transcript = []
                for r in responses:
                    t_str = r.timestamp.strftime('%I:%M %p') if r.timestamp else ""
                    meta = q_meta.get(r.question_index, {})
                    transcript.append({
                        "id": f"q-{r.id}",
                        "role": "ai",
                        "text": r.question_text,
                        "question_type": meta.get("type", "technical"),
                        "iceberg_layer": meta.get("iceberg_layer"),
                        "timestamp": t_str
                    })
                    transcript.append({
                        "id": f"a-{r.id}",
                        "role": "candidate",
                        "text": r.answer_text,
                        "timestamp": t_str
                    })

                def clean_list(text):
                    if not text:
                        return []
                    items = []
                    for line in text.split('\n'):
                        line = line.strip().lstrip('-').lstrip('*').lstrip('1234567890.').strip()
                        if line:
                            items.append(line)
                    return items

                scores_dict = score_summary["scores"]
                calculated_overall = score_summary["overall_score"]
                
                try:
                    from ai_engine.models import CandidateReview
                    review = CandidateReview.objects.get(interview=report.interview)
                    candidate_feedback = {
                        "overall_experience": review.overall_experience,
                        "ai_clarity": review.ai_clarity,
                        "ease_of_use": review.ease_of_use,
                        "technical_stability": review.technical_stability,
                        "comment": review.comment
                    }
                except:
                    candidate_feedback = None

                try:
                    from ai_engine.models import AnomalyLog
                    anomalies = AnomalyLog.objects.filter(interview=report.interview).order_by('-timestamp')
                    anomalies_data = [
                        {
                            "event_type": a.event_type,
                            "severity": a.severity,
                            "snapshot_url": a.snapshot_url,
                            "screen_snapshot_url": a.screen_snapshot_url,
                            "timestamp": a.timestamp.strftime('%H:%M:%S')
                        } for a in anomalies
                    ]
                except Exception:
                    anomalies_data = []

                return Response({
                    "id": str(report.interview.id),
                    "interview_type": score_summary["interview_type"],
                    "candidate_name": report.interview.candidate_name or report.interview.candidate.email,
                    "candidate_email": report.interview.candidate.email,
                    "profile_picture": getattr(report.interview.candidate.candidate_profile, 'profile_picture', None) if hasattr(report.interview.candidate, 'candidate_profile') else None,
                    "job_title": report.interview.job.title,
                    "overall_score": calculated_overall,
                    "overall_summary": report.overall_summary,
                    "recommendation": report.recommendation,
                    "interview_status": report.interview.status,
                    "strengths": clean_list(report.strengths),
                    "weaknesses": clean_list(report.weaknesses),
                    "transcript": transcript,
                    "scores": scores_dict,
                    "accent_score": report.accent_score,
                    "detected_accent": report.detected_accent,
                    "accent_summary": report.accent_summary,
                    "pdf_url": report.pdf_s3_url,
                    "candidate_feedback": candidate_feedback,
                    "anomalies": anomalies_data,
                    "created_at": report.created_at.strftime('%Y-%m-%d')
                }, status=status.HTTP_200_OK)
            except Report.DoesNotExist:
                return Response({"error": "Report not found"}, status=status.HTTP_404_NOT_FOUND)
        
        else:
            reports = Report.objects.select_related(
                'interview',
                'interview__job',
                'interview__candidate',
                'interview__candidate__candidate_profile'
            ).prefetch_related('interview__responses').filter(
                interview__job__recruiter=user
            )

            search_query = request.query_params.get('search', '').strip()
            if search_query:
                reports = reports.filter(
                    Q(interview__candidate__candidate_profile__full_name__icontains=search_query) |
                    Q(interview__candidate__email__icontains=search_query) |
                    Q(interview__job__title__icontains=search_query)
                )

            sort_by = request.query_params.get('sort', 'recent').strip()
            if sort_by == 'score-desc':
                reports = reports.order_by('-overall_score', '-created_at', '-id')
            elif sort_by == 'score-asc':
                reports = reports.order_by('overall_score', '-created_at', '-id')
            elif sort_by == 'name-asc':
                reports = reports.order_by('interview__candidate__candidate_profile__full_name', 'interview__candidate__email', '-created_at')
            elif sort_by == 'name-desc':
                reports = reports.order_by('-interview__candidate__candidate_profile__full_name', '-interview__candidate__email', '-created_at')
            else:  # 'recent' or default
                reports = reports.order_by('-created_at', '-id')
            
            paginator = StandardResultsSetPagination()
            paginated_reports = paginator.paginate_queryset(reports, request)
            
            from ai_engine.services.groq_service import GeminiAIService
            reports_list = []
            for r in paginated_reports:
                # Calculate mode-aware mathematical average instead of using AI overall score
                responses = list(r.interview.responses.all())
                score_summary = GeminiAIService.compute_report_scores(
                    r.interview,
                    responses,
                    fallback_overall=r.overall_score or 0,
                )
                score = score_summary["overall_score"]

                if score >= 85:
                    match_tier = "Expert Match"
                elif score >= 70:
                    match_tier = "Strong Match"
                elif score >= 50:
                    match_tier = "Good Match"
                else:
                    match_tier = "Low Match"

                status_val = "shortlisted" if r.interview.status == "shortlisted" else "rejected" if r.interview.status == "rejected" else (r.recommendation or "Maybe")
                
                total_text_chars = 0
                total_audio_chars = 0
                inv = r.interview
                if inv.resume_text:
                    total_text_chars += len(inv.resume_text)
                if inv.job and inv.job.description:
                    total_text_chars += len(inv.job.description)
                
                for resp in inv.responses.all():
                    if resp.question_text:
                        total_text_chars += len(resp.question_text)
                    if resp.answer_text:
                        total_text_chars += len(resp.answer_text)
                        total_audio_chars += len(resp.answer_text)
                
                usd_to_inr_rate = get_usd_to_inr_rate()
                
                total_reasoning_tokens = total_text_chars // 4
                total_stt_seconds = total_audio_chars // 15
                
                ai_cost_inr = round((total_reasoning_tokens * 0.0000007) * usd_to_inr_rate, 4)
                stt_cost_inr = round((total_stt_seconds * 0.0001) * usd_to_inr_rate, 4)
                cost_inr = round(((total_reasoning_tokens * 0.0000007) + (total_stt_seconds * 0.0001)) * usd_to_inr_rate, 2)
                
                reports_list.append({
                    "id": str(r.id),
                    "uuid": str(r.uuid),
                    "interview_type": score_summary["interview_type"],
                    "name": r.interview.candidate_name or r.interview.candidate.email,
                    "email": r.interview.candidate.email,
                    "profile_picture": getattr(r.interview.candidate.candidate_profile, 'profile_picture', None) if hasattr(r.interview.candidate, 'candidate_profile') else None,
                    "role": r.interview.job.title,
                    "score": score,
                    "match": match_tier,
                    "status": status_val,
                    "ai_tokens": total_reasoning_tokens,
                    "stt_seconds": total_stt_seconds,
                    "ai_cost_inr_exact": ai_cost_inr,
                    "stt_cost_inr_exact": stt_cost_inr,
                    "total_cost_inr": cost_inr,
                    "created_at": r.created_at.strftime('%Y-%m-%d')
                })
            
            return paginator.get_paginated_response(reports_list)

    def post(self, request, pk):
        user = request.user
        if user.role != 'recruiter':
            return Response({"error": "Only recruiters can update candidate status."}, status=status.HTTP_403_FORBIDDEN)
        
        status_value = request.data.get('status')
        # Map frontend actions 'hire' -> 'shortlisted', 'reject' -> 'rejected'
        if status_value == 'hire':
            status_value = 'shortlisted'
        elif status_value == 'reject':
            status_value = 'rejected'

        if status_value not in ['shortlisted', 'rejected', 'on_hold', 'pending']:
            return Response({"error": "Invalid status value"}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            interview = Interview.objects.get(id=pk, job__recruiter=user)
            interview.status = status_value
            interview.save()
            
            # Send notification email to candidate
            try:
                from ai_engine.utils.notifications_utils import send_candidate_accepted_email, send_candidate_rejected_email
                candidate_user = interview.candidate
                job_title = interview.job.title if interview.job else "the position"
                name = interview.candidate_name
                
                if status_value == 'shortlisted':
                    send_candidate_accepted_email(candidate_user, job_title, name)
                elif status_value == 'rejected':
                    send_candidate_rejected_email(candidate_user, job_title, name)
            except Exception as e:
                print(f"Error sending status update email: {e}")

            return Response({"message": f"Candidate status updated to {status_value}."})
        except Interview.DoesNotExist:
            return Response({"error": "Interview not found"}, status=status.HTTP_404_NOT_FOUND)


class LiveMonitoringDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, session_token):
        user = request.user
        if user.role != 'recruiter':
            return Response({"error": "Only recruiters can monitor live interviews."}, status=status.HTTP_403_FORBIDDEN)
        
        try:
            from django.db.models import Q
            try:
                interview_id = int(session_token)
                query = Q(id=interview_id) | Q(session_token=session_token)
            except ValueError:
                query = Q(session_token=session_token)
                
            interview = Interview.objects.select_related('job', 'candidate').get(
                query,
                job__recruiter=user
            )
            
            responses = InterviewResponse.objects.filter(interview=interview).order_by('question_index')
            
            messages = []
            for r in responses:
                t_str = r.timestamp.strftime('%I:%M %p') if r.timestamp else ""
                messages.append({
                    "id": f"q-{r.id}",
                    "role": "ai",
                    "text": r.question_text,
                    "timestamp": t_str
                })
                messages.append({
                    "id": f"a-{r.id}",
                    "role": "candidate",
                    "text": r.answer_text,
                    "timestamp": t_str
                })
            
            total_responses = responses.count()
            if total_responses > 0:
                avg_relevance = sum(r.relevance_score or 0 for r in responses) / total_responses
                avg_accuracy = sum(r.accuracy_score or 0 for r in responses) / total_responses
                avg_clarity = sum(r.clarity_score or 0 for r in responses) / total_responses
                avg_accent = sum(r.accent_score or 0 for r in responses) / total_responses
            else:
                avg_relevance = 80.0
                avg_accuracy = 80.0
                avg_clarity = 80.0
                avg_accent = 80.0

            scores = {
                "technical": round(avg_accuracy),
                "communication": round(avg_clarity),
                "accent": round(avg_accent),
                "problem_solving": round(avg_relevance)
            }

            return Response({
                "interview_id": str(interview.id),
                "candidate_name": interview.candidate_name or interview.candidate.email,
                "candidate_email": interview.candidate.email,
                "job_title": interview.job.title if interview.job else "Unknown Role",
                "match_score": interview.ats_score,
                "status": interview.status,
                "progress": total_responses,
                "messages": messages,
                "scores": scores
            }, status=status.HTTP_200_OK)
            
        except Interview.DoesNotExist:
            return Response({"error": "Interview session not found"}, status=status.HTTP_404_NOT_FOUND)

from ai_engine.models import AnomalyLog

class AnomalyLogView(APIView):
    permission_classes = [AllowAny]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request):
        token = request.data.get('token')
        event_type = request.data.get('event_type')
        severity = request.data.get('severity', 'medium')
        image = request.FILES.get('image')
        terminate = request.data.get('terminate', 'false').lower() == 'true'

        if not token or not event_type:
            return Response({"error": "token and event_type required"}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            interview = Interview.objects.get(session_token=token)
            
            snapshot_url = ""
            if image:
                import uuid
                remote_path = f"anomalies/{interview.id}_{uuid.uuid4()}.png"
                try:
                    from django.core.files.storage import default_storage
                    saved_path = default_storage.save(remote_path, image)
                    snapshot_url = request.build_absolute_uri(default_storage.url(saved_path))
                except Exception as e:
                    print(f"Failed to upload anomaly image to S3/Supabase: {e}. Falling back to local storage.")
                    try:
                        from django.core.files.storage import FileSystemStorage
                        from django.conf import settings
                        fs = FileSystemStorage(location=settings.MEDIA_ROOT, base_url=settings.MEDIA_URL)
                        
                        # We need to reset the file pointer because it might have been read by default_storage
                        image.seek(0)
                        saved_path = fs.save(remote_path, image)
                        snapshot_url = request.build_absolute_uri(fs.url(saved_path))
                    except Exception as fallback_e:
                        print(f"Fallback local storage also failed: {fallback_e}")
            
            anomaly = AnomalyLog.objects.create(
                interview=interview,
                event_type=event_type,
                severity=severity,
                snapshot_url=snapshot_url
            )

            if terminate:
                interview.status = 'malpractice'
                interview.save()
                
                # Generate a report even if terminated due to malpractice
                generate_interview_report(interview)

            # Broadcast to recruiter via WebSocket (best-effort — won't crash if Redis unavailable)
            try:
                channel_layer = get_channel_layer()
                if channel_layer:
                    async_to_sync(channel_layer.group_send)(
                        f'interview_{interview.session_token}',
                        {
                            'type': 'anomaly_event',
                            'event_type': event_type,
                            'severity': severity,
                            'snapshot_url': snapshot_url,
                            'timestamp': anomaly.timestamp.isoformat(),
                            'is_termination': terminate
                        }
                    )
            except Exception as ws_err:
                print(f"[WS] Could not broadcast anomaly event (channel layer unavailable): {ws_err}")

            # Create In-App Notification: Proctoring Anomaly
            try:
                Notification.objects.create(
                    user=interview.job.recruiter,
                    title=f"Proctoring Alert: {event_type}",
                    detail=f"Proctoring violation detected during {interview.candidate_name or interview.candidate.email}'s session: {event_type}. Severity: {severity}.",
                    notification_type="anomaly_detected"
                )
            except Exception as e:
                print(f"[NOTIFICATION ERROR] Failed to create proctoring anomaly notification: {e}")

            return Response({"status": "Anomaly logged successfully"}, status=status.HTTP_201_CREATED)
        except Interview.DoesNotExist:
            return Response({"error": "Invalid session token"}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            print(f"Error logging anomaly: {e}")
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class LiveSessionsView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            from django.db.models import Q
            search_query = request.GET.get('search', '').strip()
            interviews = Interview.objects.filter(job__recruiter=request.user, status='in_progress')
            
            if search_query:
                interviews = interviews.filter(
                    Q(candidate__email__icontains=search_query) |
                    Q(candidate_name__icontains=search_query) |
                    Q(job__title__icontains=search_query)
                )
                
            interviews = interviews.order_by('-created_at')
            
            paginator = StandardResultsSetPagination()
            paginated_interviews = paginator.paginate_queryset(interviews, request)
            
            results = []
            for interview in paginated_interviews:
                # Safely get candidate name, falling back to candidate email
                c_name = getattr(interview, 'candidate_name', None)
                if not c_name and interview.candidate:
                    c_name = getattr(interview.candidate, 'first_name', '') + ' ' + getattr(interview.candidate, 'last_name', '')
                    c_name = c_name.strip() or interview.candidate.email

                results.append({
                    "id": interview.id,
                    "candidate_name": c_name,
                    "candidate_email": interview.candidate.email if interview.candidate else None,
                    "profile_picture": getattr(interview.candidate.candidate_profile, 'profile_picture', None) if (interview.candidate and hasattr(interview.candidate, 'candidate_profile')) else None,
                    "job_title": getattr(interview.job, 'title', 'N/A') if interview.job else 'N/A',
                    "status": interview.status,
                    "session_token": str(interview.session_token) if interview.session_token else None
                })
            return paginator.get_paginated_response(results)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class UploadSnapshotView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        token = request.data.get('token')
        snapshot = request.data.get('snapshot')

        if not token or not snapshot:
            return Response({"error": "Missing token or snapshot"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            interview = Interview.objects.get(session_token=token)
            profile = interview.candidate.candidate_profile
            profile.profile_picture = snapshot
            profile.save()
            return Response({"status": "success"})
        except Interview.DoesNotExist:
            return Response({"error": "Invalid token"}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

