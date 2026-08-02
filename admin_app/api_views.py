import json
import logging
from decimal import Decimal
from functools import wraps

import requests
import stripe
from django.conf import settings
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods

from .forms import AccountPasswordChangeForm, UsernameChangeForm
from .models import Order, OrderItem, Product, ProductVariant, StackBlend
from .stack_blend_pricing import (
    stack_blend_bundle_tiers,
    stack_blend_effective_unit_price,
    stack_blend_line_total,
)
from .payments import (
    PaymentConfigurationError,
    capture_paypal_order,
    confirm_stripe_checkout,
    create_paypal_order,
    create_stripe_checkout_session,
    handle_paypal_webhook,
    handle_stripe_webhook,
    paypal_checkout_blocks_stripe,
    paypal_is_enabled,
    release_paypal_checkout,
    release_stripe_checkout,
    stripe_checkout_blocks_paypal,
)
from .services import send_contact_message, send_tracking_email

logger = logging.getLogger(__name__)


def _json_error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({'error': message}, status=status)


def api_login_required(view_func):
    """Require an authenticated session; return JSON 401 for SPA clients."""

    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return _json_error('Authentication required', status=401)
        return view_func(request, *args, **kwargs)

    return wrapped


def _parse_json(request):
    try:
        return json.loads(request.body), None
    except json.JSONDecodeError:
        return None, _json_error('Invalid JSON body')


def _media_absolute_url(request, field) -> str | None:
    """Build a public media URL without crashing on missing/broken storage files."""
    if not field:
        return None
    try:
        url = field.url
    except Exception:
        logger.exception('Failed to resolve media field URL')
        return None
    if url.startswith(('http://', 'https://')):
        return url
    return request.build_absolute_uri(url)


def _serialize_stack_blend(request, item: StackBlend, *, include_tiers: bool = False) -> dict:
    data = {
        'id': item.pk,
        'name': item.name,
        'kind': item.kind,
        'kind_label': item.get_kind_display(),
        'description': item.description,
        'price': str(item.price),
        'image_url': _media_absolute_url(request, item.image),
        'is_active': item.is_active,
        'display_order': item.display_order,
        'created_at': item.created_at.isoformat(),
        'updated_at': item.updated_at.isoformat(),
    }
    if include_tiers:
        data['bundle_tiers'] = stack_blend_bundle_tiers(item.price)
    return data


def _serialize_product_variant(variant: ProductVariant) -> dict:
    return {
        'id': variant.pk,
        'size_value': str(variant.size_value),
        'size_unit': variant.size_unit,
        'size_label': variant.size_label,
        'price': str(variant.price),
        'is_active': variant.is_active,
        'display_order': variant.display_order,
    }


def _serialize_product(request, product: Product, *, include_inactive_variants: bool = False) -> dict:
    variant_qs = product.variants.all()
    if not include_inactive_variants:
        variant_qs = variant_qs.filter(is_active=True)
    variants = [_serialize_product_variant(variant) for variant in variant_qs]
    price_from = product.price_from
    return {
        'id': product.pk,
        'name': product.name,
        'description': product.description,
        'image_url': _media_absolute_url(request, product.image),
        'variants': variants,
        'price_from': str(price_from) if price_from is not None else None,
        'created_at': product.created_at.isoformat(),
        'updated_at': product.updated_at.isoformat(),
    }


def _serialize_shipping(order: Order) -> dict:
    return {
        'line1': order.shipping_line1,
        'line2': order.shipping_line2,
        'city': order.shipping_city,
        'state': order.shipping_state,
        'postal_code': order.shipping_postal_code,
        'country': order.shipping_country,
    }


def _serialize_order_item(item: OrderItem) -> dict:
    return {
        'id': item.pk,
        'product_id': item.product_id,
        'product_variant_id': item.product_variant_id,
        'product_name': item.product_name,
        'product_description': item.product_description or None,
        'quantity': item.quantity,
        'unit_price': str(item.unit_price),
        'line_total': str(item.line_total),
    }


def _serialize_order_summary(order: Order) -> dict:
    return {
        'id': order.pk,
        'status': order.status,
        'status_label': order.get_status_display(),
        'customer_name': order.customer_name,
        'customer_email': order.customer_email,
        'total': str(order.total),
        'item_count': order.items.count(),
        'payment_provider': order.payment_provider or None,
        'payment_provider_label': (
            order.get_payment_provider_display() if order.payment_provider else None
        ),
        'paid_at': order.paid_at.isoformat() if order.paid_at else None,
        'is_paid': order.status == Order.Status.PAID,
        'tracking_number': order.tracking_number or None,
        'tracking_emailed_at': (
            order.tracking_emailed_at.isoformat()
            if order.tracking_emailed_at else None
        ),
        'created_at': order.created_at.isoformat(),
    }


def _serialize_order_detail(order: Order) -> dict:
    data = _serialize_order_summary(order)
    data.update({
        'shipping_address': _serialize_shipping(order),
        'items': [_serialize_order_item(item) for item in order.items.all()],
        'updated_at': order.updated_at.isoformat(),
        'stripe_checkout_pending': stripe_checkout_blocks_paypal(order),
        'paypal_checkout_pending': paypal_checkout_blocks_stripe(order),
    })
    return data


@require_GET
def health(request):
    return JsonResponse({
        'status': 'ok',
        'service': 'Samsonllc API',
    })


@require_GET
@ensure_csrf_cookie
def session(request):
    user = request.user
    if not user.is_authenticated:
        return JsonResponse({'authenticated': False})
    return JsonResponse({
        'authenticated': True,
        'user': {
            'id': user.pk,
            'username': user.username,
        },
    })


@require_http_methods(['POST'])
def login_view(request):
    payload, error = _parse_json(request)
    if error:
        return error

    username = (payload.get('username') or '').strip()
    password = payload.get('password') or ''
    if not username or not password:
        return _json_error('Username and password are required')

    user = authenticate(request, username=username, password=password)
    if user is None:
        return _json_error('Invalid credentials', status=401)

    login(request, user)
    return JsonResponse({
        'authenticated': True,
        'user': {
            'id': user.pk,
            'username': user.username,
        },
    })


@require_http_methods(['POST'])
@api_login_required
def logout_view(request):
    logout(request)
    return JsonResponse({'authenticated': False})


@require_GET
def payment_config(request):
    from django.conf import settings
    enabled = paypal_is_enabled()
    return JsonResponse({
        'stripe_publishable_key': settings.STRIPE_PUBLISHABLE_KEY or None,
        'paypal_client_id': settings.PAYPAL_CLIENT_ID if enabled else None,
        'paypal_mode': settings.PAYPAL_MODE,
        'stripe_enabled': bool(settings.STRIPE_SECRET_KEY),
        'paypal_enabled': enabled,
    })


@require_GET
def order_detail(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=pk)
    return JsonResponse({'order': _serialize_order_detail(order)})


@csrf_exempt
@require_http_methods(['POST'])
def order_pay_stripe(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=pk)
    try:
        result = create_stripe_checkout_session(order)
    except PaymentConfigurationError as exc:
        return _json_error(str(exc), status=503)
    except ValueError as exc:
        return _json_error(str(exc))
    except stripe.error.StripeError as exc:
        return _json_error(f'Stripe error: {exc.user_message or exc}', status=502)
    if not result.get('checkout_url'):
        return _json_error('Stripe did not return a checkout URL.', status=502)
    return JsonResponse({
        'provider': 'stripe',
        'checkout_url': result['checkout_url'],
        'session_id': result['session_id'],
        'order_id': order.pk,
    })


@csrf_exempt
@require_http_methods(['POST'])
def order_release_stripe(request, pk):
    """Expire an abandoned Stripe Checkout session so PayPal can be used."""
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=pk)
    try:
        released = release_stripe_checkout(order)
    except stripe.error.StripeError as exc:
        return _json_error(f'Stripe error: {exc.user_message or exc}', status=502)
    return JsonResponse({
        'released': released,
        'order': _serialize_order_detail(order),
    })


@csrf_exempt
@require_http_methods(['POST'])
def order_release_paypal(request, pk):
    """Release an abandoned PayPal Checkout so card payment can be used."""
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=pk)
    try:
        released = release_paypal_checkout(order)
    except requests.HTTPError as exc:
        return _json_error(f'PayPal error: {exc}', status=502)
    return JsonResponse({
        'released': released,
        'order': _serialize_order_detail(order),
    })


@csrf_exempt
@require_http_methods(['POST'])
def order_pay_paypal(request, pk):
    if not paypal_is_enabled():
        return _json_error(
            'PayPal checkout is temporarily unavailable.',
            status=503,
        )
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=pk)
    try:
        result = create_paypal_order(order)
    except PaymentConfigurationError as exc:
        return _json_error(str(exc), status=503)
    except ValueError as exc:
        return _json_error(str(exc))
    except requests.HTTPError as exc:
        return _json_error(f'PayPal error: {exc}', status=502)
    return JsonResponse({
        'provider': 'paypal',
        'approval_url': result['approval_url'],
        'paypal_order_id': result['paypal_order_id'],
        'order_id': order.pk,
    })


@csrf_exempt
@require_http_methods(['POST'])
def order_stripe_confirm(request, pk):
    """Confirm Stripe payment on success page if webhook is delayed or missing."""
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=pk)
    payload, error = _parse_json(request)
    if error:
        return error
    session_id = (payload.get('session_id') or '').strip() or None
    try:
        order = confirm_stripe_checkout(order, session_id=session_id)
    except PaymentConfigurationError as exc:
        return _json_error(str(exc), status=503)
    except ValueError as exc:
        return _json_error(str(exc))
    except stripe.error.StripeError as exc:
        return _json_error(f'Stripe error: {exc.user_message or exc}', status=502)
    return JsonResponse({'order': _serialize_order_detail(order)})


@csrf_exempt
@require_http_methods(['POST'])
def order_paypal_capture(request, pk):
    """Call after customer approves PayPal (return URL) if webhook is delayed."""
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=pk)
    try:
        order = capture_paypal_order(order)
    except PaymentConfigurationError as exc:
        return _json_error(str(exc), status=503)
    except ValueError as exc:
        return _json_error(str(exc))
    except requests.HTTPError as exc:
        return _json_error(f'PayPal capture failed: {exc}', status=502)
    return JsonResponse({'order': _serialize_order_detail(order)})


@csrf_exempt
@require_http_methods(['POST'])
def stripe_webhook(request):
    signature = request.META.get('HTTP_STRIPE_SIGNATURE', '')
    try:
        order = handle_stripe_webhook(request.body, signature)
    except Exception as exc:
        logger.exception('Stripe webhook failed')
        return _json_error(str(exc), status=400)
    return JsonResponse({'received': True, 'order_id': order.pk if order else None})


@csrf_exempt
@require_http_methods(['POST'])
def paypal_webhook(request):
    payload, error = _parse_json(request)
    if error:
        return error
    try:
        order = handle_paypal_webhook(payload)
    except Exception as exc:
        return _json_error(str(exc), status=400)
    return JsonResponse({'received': True, 'order_id': order.pk if order else None})


@require_GET
@require_GET
def product_list(request):
    try:
        products = Product.objects.prefetch_related('variants').all()
        return JsonResponse({
            'products': [
                _serialize_product(request, product) for product in products
            ],
        })
    except Exception:
        logger.exception('product_list failed')
        return _json_error('Failed to load products', status=500)


@require_GET
def stack_blend_list(request):
    """Public list — active items only; ?landing=1 returns top 4 for homepage."""
    try:
        items = StackBlend.objects.filter(is_active=True)
        if request.GET.get('landing') in ('1', 'true', 'yes'):
            items = items[:4]
        return JsonResponse({
            'stack_blends': [
                _serialize_stack_blend(request, item) for item in items
            ],
        })
    except Exception:
        logger.exception('stack_blend_list failed')
        return _json_error('Failed to load stacks & blends', status=500)


@require_GET
def stack_blend_detail(request, pk):
    item = get_object_or_404(StackBlend, pk=pk, is_active=True)
    return JsonResponse({
        'stack_blend': _serialize_stack_blend(request, item, include_tiers=True),
    })


@csrf_exempt
@require_http_methods(['POST'])
def contact_submit(request):
    """Public contact form — sends to CONTACT_EMAIL."""
    payload, error = _parse_json(request)
    if error:
        return error

    name = (payload.get('name') or '').strip()
    email = (payload.get('email') or '').strip()
    message = (payload.get('message') or '').strip()

    if not name:
        return _json_error('Name is required')
    if not email:
        return _json_error('Email is required')
    if '@' not in email or len(email) > 254:
        return _json_error('Enter a valid email address')
    if not message:
        return _json_error('Message is required')
    if len(message) > 5000:
        return _json_error('Message is too long')

    try:
        send_contact_message(name, email, message)
    except Exception as exc:
        return _json_error(f'Could not send message: {exc}', status=502)

    return JsonResponse({'ok': True})


@csrf_exempt
@require_http_methods(['POST'])
def order_create(request):
    """Public checkout — customer frontend submits orders here."""
    payload, error = _parse_json(request)
    if error:
        return error

    customer_name = (payload.get('customer_name') or '').strip()
    customer_email = (payload.get('customer_email') or '').strip()
    shipping = payload.get('shipping_address') or {}
    items = payload.get('items') or []

    if not customer_name:
        return _json_error('customer_name is required')
    if not customer_email:
        return _json_error('customer_email is required')

    required_shipping = ('line1', 'city', 'state', 'postal_code')
    for field in required_shipping:
        if not (shipping.get(field) or '').strip():
            return _json_error(f'shipping_address.{field} is required')

    if not items:
        return _json_error('items must contain at least one product')

    with transaction.atomic():
        order = Order.objects.create(
            customer_name=customer_name,
            customer_email=customer_email,
            shipping_line1=shipping.get('line1', '').strip(),
            shipping_line2=(shipping.get('line2') or '').strip(),
            shipping_city=shipping.get('city', '').strip(),
            shipping_state=shipping.get('state', '').strip(),
            shipping_postal_code=shipping.get('postal_code', '').strip(),
            shipping_country=(shipping.get('country') or 'US').strip(),
            status=Order.Status.PENDING,
        )

        for entry in items:
            product_variant_id = entry.get('product_variant_id')
            stack_blend_id = entry.get('stack_blend_id')
            product_id = entry.get('product_id')

            if sum(bool(x) for x in (product_variant_id, stack_blend_id, product_id)) != 1:
                return _json_error(
                    'Each item must have exactly one of product_variant_id, '
                    'stack_blend_id, or product_id',
                )

            try:
                quantity = int(entry.get('quantity', 1))
            except (TypeError, ValueError):
                return _json_error('Each item needs a valid quantity')

            if quantity < 1:
                return _json_error('quantity must be at least 1')

            if stack_blend_id:
                try:
                    stack_blend_id = int(stack_blend_id)
                except (TypeError, ValueError):
                    return _json_error('stack_blend_id must be an integer')

                stack_blend = StackBlend.objects.filter(
                    pk=stack_blend_id,
                    is_active=True,
                ).first()
                if stack_blend is None:
                    return _json_error(
                        f'Stack / blend {stack_blend_id} not found',
                        status=404,
                    )
                unit_price = stack_blend_effective_unit_price(
                    stack_blend.price,
                    quantity,
                )
                OrderItem.objects.create(
                    order=order,
                    stack_blend=stack_blend,
                    product_name=stack_blend.name,
                    quantity=quantity,
                    unit_price=unit_price,
                )
                continue

            if product_variant_id:
                try:
                    product_variant_id = int(product_variant_id)
                except (TypeError, ValueError):
                    return _json_error('product_variant_id must be an integer')

                variant = ProductVariant.objects.select_related('product').filter(
                    pk=product_variant_id,
                    is_active=True,
                ).first()
                if variant is None:
                    return _json_error(
                        f'Product variant {product_variant_id} not found',
                        status=404,
                    )
                product = variant.product
                OrderItem.objects.create(
                    order=order,
                    product=product,
                    product_variant=variant,
                    product_name=f'{product.name} — {variant.size_label}',
                    product_description=product.description,
                    quantity=quantity,
                    unit_price=variant.price,
                )
                continue

            if product_id:
                try:
                    product_id = int(product_id)
                except (TypeError, ValueError):
                    return _json_error('product_id must be an integer')

                product = Product.objects.filter(pk=product_id).first()
                if product is None:
                    return _json_error(f'Product {product_id} not found', status=404)

                active_variants = product.variants.filter(is_active=True)
                if active_variants.count() != 1:
                    return _json_error(
                        f'Product {product_id} requires product_variant_id',
                    )
                variant = active_variants.first()
                OrderItem.objects.create(
                    order=order,
                    product=product,
                    product_variant=variant,
                    product_name=f'{product.name} — {variant.size_label}',
                    product_description=product.description,
                    quantity=quantity,
                    unit_price=variant.price,
                )
                continue

            return _json_error('Each item needs a product_variant_id or stack_blend_id')

    order.refresh_from_db()
    return JsonResponse({'order': _serialize_order_detail(order)}, status=201)


@require_GET
@api_login_required
def admin_order_list(request):
    orders = Order.objects.prefetch_related('items').all()

    email_query = (request.GET.get('email') or '').strip()
    if email_query:
        orders = orders.filter(customer_email__icontains=email_query)

    status_filter = (request.GET.get('status') or '').strip()
    if status_filter:
        orders = orders.filter(status=status_filter)

    return JsonResponse({
        'orders': [_serialize_order_detail(order) for order in orders],
        'status_choices': [
            {'value': value, 'label': label}
            for value, label in Order.Status.choices
        ],
    })


@require_http_methods(['GET', 'PATCH', 'DELETE'])
@api_login_required
def admin_order_detail(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=pk)

    if request.method == 'GET':
        return JsonResponse({'order': _serialize_order_detail(order)})

    if request.method == 'DELETE':
        order_id = order.pk
        order.delete()
        return JsonResponse({'deleted': True, 'id': order_id})

    payload, error = _parse_json(request)
    if error:
        return error

    if 'status' in payload:
        status = payload['status']
        valid_statuses = {choice[0] for choice in Order.Status.choices}
        if status not in valid_statuses:
            return _json_error(f'status must be one of: {", ".join(sorted(valid_statuses))}')
        order.status = status

    if 'tracking_number' in payload:
        order.tracking_number = (payload['tracking_number'] or '').strip()

    order.save()
    return JsonResponse({'order': _serialize_order_detail(order)})


@require_http_methods(['POST'])
@api_login_required
def admin_order_send_tracking(request, pk):
    order = get_object_or_404(Order.objects.prefetch_related('items'), pk=pk)
    payload, error = _parse_json(request)
    if error:
        return error

    if payload.get('tracking_number'):
        order.tracking_number = payload['tracking_number'].strip()
        order.save(update_fields=['tracking_number', 'updated_at'])

    if not order.tracking_number:
        return _json_error('tracking_number is required')

    try:
        send_tracking_email(order)
    except Exception as exc:
        return _json_error(f'Failed to send email: {exc}', status=500)

    if order.status == Order.Status.PAID:
        order.status = Order.Status.SHIPPED
        order.save(update_fields=['status', 'updated_at'])

    console_only = (
        settings.EMAIL_BACKEND == 'django.core.mail.backends.console.EmailBackend'
    )
    return JsonResponse({
        'sent': True,
        'delivered': not console_only,
        'warning': (
            'Email logged to server console only (SMTP not configured). '
            'Customer did not receive a message.'
            if console_only
            else None
        ),
        'to': order.customer_email,
        'order': _serialize_order_detail(order),
    })


def _parse_variants_payload(raw_variants):
    if raw_variants is None:
        return None, _json_error('variants are required')
    if isinstance(raw_variants, str):
        try:
            raw_variants = json.loads(raw_variants)
        except json.JSONDecodeError:
            return None, _json_error('variants must be valid JSON')
    if not isinstance(raw_variants, list) or len(raw_variants) == 0:
        return None, _json_error('At least one variant is required')

    cleaned = []
    seen_sizes = set()
    for index, item in enumerate(raw_variants):
        if not isinstance(item, dict):
            return None, _json_error(f'variants[{index}] must be an object')

        size_value = item.get('size_value')
        size_unit = (item.get('size_unit') or '').strip().lower()
        price = item.get('price')
        is_active = item.get('is_active', True)
        display_order = item.get('display_order', index)

        if size_unit not in {ProductVariant.SizeUnit.MG, ProductVariant.SizeUnit.ML}:
            return None, _json_error(
                f'variants[{index}].size_unit must be mg or ml',
            )
        try:
            size_decimal = Decimal(str(size_value))
            price_decimal = Decimal(str(price))
        except Exception:
            return None, _json_error(
                f'variants[{index}] needs valid size_value and price numbers',
            )
        if size_decimal <= 0:
            return None, _json_error(f'variants[{index}].size_value must be > 0')
        if price_decimal < 0:
            return None, _json_error(f'variants[{index}].price must be >= 0')

        key = (str(size_decimal), size_unit)
        if key in seen_sizes:
            return None, _json_error(
                f'Duplicate size {size_decimal} {size_unit} in variants',
            )
        seen_sizes.add(key)

        cleaned.append({
            'id': item.get('id'),
            'size_value': size_decimal,
            'size_unit': size_unit,
            'price': price_decimal,
            'is_active': bool(is_active),
            'display_order': int(display_order) if display_order is not None else index,
        })

    return cleaned, None


def _apply_variants(product: Product, variants: list[dict], *, replace: bool) -> None:
    if replace:
        keep_ids = []
        for data in variants:
            variant_id = data.get('id')
            if variant_id:
                variant = product.variants.filter(pk=variant_id).first()
                if variant:
                    variant.size_value = data['size_value']
                    variant.size_unit = data['size_unit']
                    variant.price = data['price']
                    variant.is_active = data['is_active']
                    variant.display_order = data['display_order']
                    variant.save()
                    keep_ids.append(variant.pk)
                    continue
            created = ProductVariant.objects.create(
                product=product,
                size_value=data['size_value'],
                size_unit=data['size_unit'],
                price=data['price'],
                is_active=data['is_active'],
                display_order=data['display_order'],
            )
            keep_ids.append(created.pk)
        product.variants.exclude(pk__in=keep_ids).delete()
        return

    for data in variants:
        ProductVariant.objects.create(
            product=product,
            size_value=data['size_value'],
            size_unit=data['size_unit'],
            price=data['price'],
            is_active=data['is_active'],
            display_order=data['display_order'],
        )


@require_http_methods(['GET', 'POST'])
@api_login_required
def admin_product_list(request):
    if request.method == 'GET':
        query = (request.GET.get('q') or '').strip().lower()
        products = list(Product.objects.prefetch_related('variants').all())
        if query:
            products = [
                product for product in products
                if query in product.name.lower()
                or query in (product.description or '').lower()
            ]
        return JsonResponse({
            'products': [
                _serialize_product(request, product, include_inactive_variants=True)
                for product in products
            ],
        })

    # POST — create product (JSON or multipart)
    content_type = (request.content_type or '').split(';')[0].strip().lower()
    if content_type == 'multipart/form-data':
        name = (request.POST.get('name') or '').strip()
        description = (request.POST.get('description') or '').strip()
        image = request.FILES.get('image')
        variants, error = _parse_variants_payload(request.POST.get('variants'))
        if error:
            return error
    else:
        payload, error = _parse_json(request)
        if error:
            return error
        name = (payload.get('name') or '').strip()
        description = (payload.get('description') or '').strip()
        image = None
        variants, error = _parse_variants_payload(payload.get('variants'))
        if error:
            return error

    if not name:
        return _json_error('name is required')
    if not description:
        return _json_error('description is required')
    if image is None and content_type == 'multipart/form-data':
        return _json_error('image is required')
    if image is None:
        return _json_error('Upload an image using multipart/form-data')

    try:
        with transaction.atomic():
            product = Product.objects.create(
                name=name,
                description=description,
                image=image,
            )
            _apply_variants(product, variants, replace=False)
    except Exception as exc:
        return _json_error(f'Failed to create product: {exc}', status=500)

    product = Product.objects.prefetch_related('variants').get(pk=product.pk)
    return JsonResponse(
        {
            'product': _serialize_product(
                request, product, include_inactive_variants=True,
            ),
        },
        status=201,
    )


@require_http_methods(['GET', 'PATCH', 'POST', 'DELETE'])
@api_login_required
def admin_product_detail(request, pk):
    product = get_object_or_404(
        Product.objects.prefetch_related('variants'),
        pk=pk,
    )

    if request.method == 'GET':
        return JsonResponse({
            'product': _serialize_product(
                request, product, include_inactive_variants=True,
            ),
        })

    if request.method == 'DELETE':
        if product.image:
            product.image.delete(save=False)
        product.delete()
        return JsonResponse({'deleted': True, 'id': pk})

    # PATCH or POST (multipart updates often use POST)
    content_type = (request.content_type or '').split(';')[0].strip().lower()
    if content_type == 'multipart/form-data':
        if 'name' in request.POST:
            name = (request.POST.get('name') or '').strip()
            if not name:
                return _json_error('name is required')
            product.name = name
        if 'description' in request.POST:
            description = (request.POST.get('description') or '').strip()
            if not description:
                return _json_error('description is required')
            product.description = description
        if request.FILES.get('image'):
            if product.image:
                product.image.delete(save=False)
            product.image = request.FILES['image']
        variants = None
        if 'variants' in request.POST:
            variants, error = _parse_variants_payload(request.POST.get('variants'))
            if error:
                return error
    else:
        payload, error = _parse_json(request)
        if error:
            return error
        if 'name' in payload:
            name = (payload.get('name') or '').strip()
            if not name:
                return _json_error('name is required')
            product.name = name
        if 'description' in payload:
            description = (payload.get('description') or '').strip()
            if not description:
                return _json_error('description is required')
            product.description = description
        variants = None
        if 'variants' in payload:
            variants, error = _parse_variants_payload(payload.get('variants'))
            if error:
                return error

    try:
        with transaction.atomic():
            product.save()
            if variants is not None:
                _apply_variants(product, variants, replace=True)
    except Exception as exc:
        return _json_error(f'Failed to update product: {exc}', status=500)

    product = Product.objects.prefetch_related('variants').get(pk=product.pk)
    return JsonResponse({
        'product': _serialize_product(
            request, product, include_inactive_variants=True,
        ),
    })


@require_http_methods(['GET', 'POST'])
@api_login_required
def admin_stack_blend_list(request):
    if request.method == 'GET':
        items = StackBlend.objects.all()
        return JsonResponse({
            'stack_blends': [
                _serialize_stack_blend(request, item) for item in items
            ],
        })

    content_type = (request.content_type or '').split(';')[0].strip().lower()
    if content_type == 'multipart/form-data':
        name = (request.POST.get('name') or '').strip()
        kind = (request.POST.get('kind') or StackBlend.Kind.BLEND).strip()
        description = (request.POST.get('description') or '').strip()
        price = request.POST.get('price')
        display_order = request.POST.get('display_order', 0)
        is_active = request.POST.get('is_active', 'true')
        image = request.FILES.get('image')
    else:
        payload, error = _parse_json(request)
        if error:
            return error
        name = (payload.get('name') or '').strip()
        kind = (payload.get('kind') or StackBlend.Kind.BLEND).strip()
        description = (payload.get('description') or '').strip()
        price = payload.get('price')
        display_order = payload.get('display_order', 0)
        is_active = payload.get('is_active', True)
        image = None

    if not name:
        return _json_error('name is required')
    if kind not in {StackBlend.Kind.STACK, StackBlend.Kind.BLEND}:
        return _json_error('kind must be stack or blend')
    if image is None:
        return _json_error('image is required (use multipart/form-data)')
    try:
        price_decimal = Decimal(str(price))
        order_int = int(display_order)
    except Exception:
        return _json_error('price and display_order must be valid numbers')
    if price_decimal < 0:
        return _json_error('price must be >= 0')

    active = str(is_active).lower() in ('true', '1', 'yes', 'on')
    item = StackBlend.objects.create(
        name=name,
        kind=kind,
        description=description,
        price=price_decimal,
        display_order=order_int,
        is_active=active,
        image=image,
    )
    return JsonResponse(
        {'stack_blend': _serialize_stack_blend(request, item)},
        status=201,
    )


@require_http_methods(['GET', 'PATCH', 'POST', 'DELETE'])
@api_login_required
def admin_stack_blend_detail(request, pk):
    item = get_object_or_404(StackBlend, pk=pk)

    if request.method == 'GET':
        return JsonResponse({'stack_blend': _serialize_stack_blend(request, item)})

    if request.method == 'DELETE':
        if item.image:
            item.image.delete(save=False)
        item.delete()
        return JsonResponse({'deleted': True, 'id': pk})

    content_type = (request.content_type or '').split(';')[0].strip().lower()
    if content_type == 'multipart/form-data':
        data = request.POST
        files = request.FILES
    else:
        payload, error = _parse_json(request)
        if error:
            return error
        data = payload
        files = {}

    if 'name' in data:
        name = (data.get('name') or '').strip()
        if not name:
            return _json_error('name is required')
        item.name = name
    if 'kind' in data:
        kind = (data.get('kind') or '').strip()
        if kind not in {StackBlend.Kind.STACK, StackBlend.Kind.BLEND}:
            return _json_error('kind must be stack or blend')
        item.kind = kind
    if 'description' in data:
        item.description = (data.get('description') or '').strip()
    if 'price' in data:
        try:
            price_decimal = Decimal(str(data.get('price')))
        except Exception:
            return _json_error('price must be a valid number')
        if price_decimal < 0:
            return _json_error('price must be >= 0')
        item.price = price_decimal
    if 'display_order' in data:
        try:
            item.display_order = int(data.get('display_order'))
        except Exception:
            return _json_error('display_order must be an integer')
    if 'is_active' in data:
        raw = data.get('is_active')
        item.is_active = str(raw).lower() in ('true', '1', 'yes', 'on')
    if files.get('image'):
        if item.image:
            item.image.delete(save=False)
        item.image = files['image']

    item.save()
    return JsonResponse({'stack_blend': _serialize_stack_blend(request, item)})


@require_http_methods(['POST'])
@api_login_required
def admin_account_username(request):
    payload, error = _parse_json(request)
    if error:
        return error
    form = UsernameChangeForm(payload, instance=request.user)
    if not form.is_valid():
        first_errors = []
        for field_errors in form.errors.values():
            first_errors.extend(field_errors)
        return _json_error(first_errors[0] if first_errors else 'Invalid username')
    form.save()
    return JsonResponse({
        'user': {
            'id': request.user.pk,
            'username': request.user.username,
        },
    })


@require_http_methods(['POST'])
@api_login_required
def admin_account_password(request):
    payload, error = _parse_json(request)
    if error:
        return error
    form = AccountPasswordChangeForm(user=request.user, data={
        'old_password': payload.get('old_password') or '',
        'new_password1': payload.get('new_password1') or '',
        'new_password2': payload.get('new_password2') or '',
    })
    if not form.is_valid():
        first_errors = []
        for field_errors in form.errors.values():
            first_errors.extend(field_errors)
        return _json_error(first_errors[0] if first_errors else 'Invalid password')
    user = form.save()
    update_session_auth_hash(request, user)
    return JsonResponse({'ok': True})
