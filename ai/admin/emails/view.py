from django.db.models.fields import TextField
from django.http import HttpRequest, HttpResponseForbidden
from django.template.response import TemplateResponse
from django.shortcuts import render, redirect
from django.contrib import messages
from django.db import IntegrityError
from django.db.models import Q
# from django.forms import forms, ModelForm 
from django.forms import Form, ModelForm, EmailField, TextInput, CharField, Textarea, EmailInput
from urllib.parse import urlencode
from ai.services.user_directory import display_name_for_user
from ai.email import send_email_message_dl
from ai.models import UserToEmailDictionary, EmailSubscriptions, EmailSubscriptionTypes
from ai.admin.site import ai_admin_site

from .reg import can_access, TITLE




def view(request: HttpRequest) -> TemplateResponse:
    if not can_access(request):
        return HttpResponseForbidden("Access denied")

    # Две независимые формы на странице → два экземпляра форм в контексте
    form = UserToEmailForm()
    email_form = TestEmailForm()

    if request.method == "POST":
        action = request.POST.get("action")

        # ---- удаление записи ----
        if action == "delete":
            try:
                pk = int(request.POST.get("pk") or "")
            except (TypeError, ValueError):
                messages.error(request, "Некорректная запись.")
                return redirect(request.path)
            deleted, _ = UserToEmailDictionary.objects.filter(pk=pk).delete()
            if deleted:
                messages.success(request, "Запись удалена.")
            else:
                messages.error(request, "Запись не найдена.")
            return redirect(request.path)

        # ---- отправка тестового письма ----
        if action == "send_test_email":
            email_form = TestEmailForm(request.POST)
            if email_form.is_valid():
                try:
                    send_test_email(**email_form.cleaned_data)
                except Exception as exc:  # smtplib.SMTPException, OSError, ...
                    messages.error(request, f"Не удалось отправить письмо: {exc}")
                else:
                    messages.success(
                        request,
                        f"Письмо отправлено на {email_form.cleaned_data['to']}",
                    )
                    return redirect(request.path)  # PRG

        # ---- сохранение подписок на рассылки ----
        elif action == "save_subscriptions":
            target_user = (request.POST.get("sub_user") or "").strip()
            if not target_user:
                messages.error(request, "Не выбран пользователь для настройки подписок.")
                return redirect(request.path)

            for sub_value, _ in EmailSubscriptionTypes.choices:
                if f"sub_{sub_value}" in request.POST:
                    EmailSubscriptions.objects.get_or_create(
                        user=target_user,
                        subscription_type=sub_value,
                    )
                else:
                    EmailSubscriptions.objects.filter(
                        user=target_user,
                        subscription_type=sub_value,
                    ).delete()

            messages.success(request, f"Подписки для «{target_user}» сохранены.")
            return redirect(f"{request.path}?{urlencode({'sub_user': target_user})}")
          
        # ---- добавление записи (существующая логика) ----
        else:
            form = UserToEmailForm(request.POST)
            if form.is_valid():
                try:
                    form.save()
                    messages.success(request, "Запись добавлена.")
                except IntegrityError:
                    form.add_error("user", "Такой пользователь уже есть в справочнике.")
                else:
                    return redirect(request.path)

    # --- GET: список + поиск ---
    q = (request.GET.get("q") or "").strip()
    qs = UserToEmailDictionary.objects.all()
    if q:
        qs = qs.filter(Q(user__icontains=q) | Q(email__icontains=q))

   # --- GET: данные для секции подписок ---
    all_users = list(
        UserToEmailDictionary.objects.values_list("user", flat=True).order_by("user")
    )
    current_user_name = (display_name_for_user(request.user) or "").strip()
    selected_sub_user = (request.GET.get("sub_user") or "").strip()

    if not selected_sub_user:
        if current_user_name in all_users:
            selected_sub_user = current_user_name
        elif all_users:
            selected_sub_user = all_users[0]
        else:
            selected_sub_user = ""

    if selected_sub_user:
        active_subs = set(
            EmailSubscriptions.objects.filter(user=selected_sub_user).values_list(
                "subscription_type", flat=True
            )
        )
    else:
        active_subs = set()

    subscriptions_list = [
        {
            "value": value,
            "label": label,
            "is_subscribed": value in active_subs,
        }
        for value, label in EmailSubscriptionTypes.choices
    ]

    context = {
        **ai_admin_site.each_context(request),
        "title": TITLE,
        "form": form,
        "email_form": email_form,
        "rows": qs,
        "filters": {"q": q},
        # Контекст для подписок:
        "all_users": all_users,
        "selected_sub_user": selected_sub_user,
        "subscriptions_list": subscriptions_list,
    }
    return TemplateResponse(request, "admin/ai/emails.html", context)


# --- Functions ---

def send_test_email(*, to: str, subject: str, body: str) -> None:
  recipients = [i.strip() for i in to.split(",")]
  send_email_message_dl(recipients, subject, body)
  # from ai.admin.emails.funcs import send_tasks_notifications 
  # send_tasks_notifications()
  
  return

# --- Forms ---
class UserToEmailForm(ModelForm):
  class Meta:
    model = UserToEmailDictionary
    fields = ("user", "email")
    widgets = {
        "user": TextInput(attrs={"placeholder": "Иванов Иван"}),
        "email": EmailInput(attrs={"placeholder": "ivanov@example.com"}),
    }
    
class TestEmailForm(Form):
  to = CharField(
      label="Кому",
      widget=TextInput(
        attrs={
          "placeholder": "user1@ex.com, user2@ex.com",
          "style": "width: 70%;"
        }
      ),
  )
  subject = CharField(
      label="Тема",
      max_length=255,
      widget=TextInput(attrs={"placeholder": "Тема"}),
  )
  body = CharField(
      label="Сообщение",
      widget=Textarea(
        attrs={
          "placeholder": "Текст сообщения",
          "rows": 8,
          "style": "width: 100%; resize: none;"
        }
      ),
  )
