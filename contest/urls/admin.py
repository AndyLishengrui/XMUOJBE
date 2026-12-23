from django.conf.urls import url

from ..views.admin import (ContestAnnouncementAPI, ContestAPI, ContestTeacherListAPI,
                           ACMContestHelper, DownloadContestSubmissions, ExamDashboardAPI,
                           ExamPasswordAPI, ExamPasswordSaveAPI, ExamPasswordResetNowAPI,
                           ExamPasswordRestoreNowAPI, ExamPasswordExportAPI)

urlpatterns = [
    url(r"^contest/?$", ContestAPI.as_view(), name="contest_admin_api"),
    url(r"^exam_dashboard/?$", ExamDashboardAPI.as_view(), name="exam_dashboard_api"),
    url(r"^exam_password/?$", ExamPasswordAPI.as_view(), name="exam_password_api"),
    url(r"^exam_password/save/?$", ExamPasswordSaveAPI.as_view(), name="exam_password_save_api"),
    url(r"^exam_password/reset_now/?$", ExamPasswordResetNowAPI.as_view(), name="exam_password_reset_now_api"),
    url(r"^exam_password/restore_now/?$", ExamPasswordRestoreNowAPI.as_view(), name="exam_password_restore_now_api"),
    url(r"^exam_password/export/?$", ExamPasswordExportAPI.as_view(), name="exam_password_export_api"),
    url(r"^contest_teachers/?$", ContestTeacherListAPI.as_view(), name="contest_teacher_list_admin_api"),
    url(r"^contest/announcement/?$", ContestAnnouncementAPI.as_view(), name="contest_announcement_admin_api"),
    url(r"^contest/acm_helper/?$", ACMContestHelper.as_view(), name="acm_contest_helper"),
    url(r"^download_submissions/?$", DownloadContestSubmissions.as_view(), name="acm_contest_helper"),
]
