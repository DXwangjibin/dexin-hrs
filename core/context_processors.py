from django.conf import settings

from .access import ALL, is_gl, person_of, scope


def roles(request):
    user = request.user
    brand = {"company_name": settings.COMPANY_NAME, "system_name": settings.SYSTEM_NAME}
    if not user.is_authenticated:
        return {"is_gl": False, **brand}
    return {"is_gl": is_gl(user), "me": person_of(user), "can_view_all": scope(user) == ALL, **brand}
