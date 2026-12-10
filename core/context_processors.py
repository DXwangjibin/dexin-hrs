from .access import ALL, is_gl, person_of, scope


def roles(request):
    user = request.user
    if not user.is_authenticated:
        return {"is_gl": False}
    return {"is_gl": is_gl(user), "me": person_of(user), "can_view_all": scope(user) == ALL}
