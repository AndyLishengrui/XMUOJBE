from django.conf.urls import url

from ..views.admin import (ContestAnnouncementAPI, ContestAPI, ContestTeacherListAPI,
                           ACMContestHelper, DownloadContestSubmissions, ExamDashboardAPI)

urlpatterns = [
    url(r"^contest/?$", ContestAPI.as_view(), name="contest_admin_api"),
    url(r"^exam_dashboard/?$", ExamDashboardAPI.as_view(), name="exam_dashboard_api"),
    url(r"^contest_teachers/?$", ContestTeacherListAPI.as_view(), name="contest_teacher_list_admin_api"),
    url(r"^contest/announcement/?$", ContestAnnouncementAPI.as_view(), name="contest_announcement_admin_api"),
    url(r"^contest/acm_helper/?$", ACMContestHelper.as_view(), name="acm_contest_helper"),
    url(r"^download_submissions/?$", DownloadContestSubmissions.as_view(), name="acm_contest_helper"),
]
