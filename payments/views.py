"""
Views for Payments app
- Payment processing
- Razorpay integration
- Refund management
- Invoice generation
"""

from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_http_methods, require_POST
from django.contrib import messages
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from .models import Payment, PaymentMethod, Refund, Invoice
from .forms import PaymentForm, RazorpayPaymentForm
from bookings.models import Booking
import razorpay
from razorpay.errors import SignatureVerificationError, BadRequestError
from django.conf import settings
import uuid
from django.http import HttpResponseForbidden
import hmac
import hashlib


def get_razorpay_client():
    """Return a configured Razorpay client or None if keys are missing/invalid."""
    key_id = getattr(settings, 'RAZORPAY_KEY_ID', '') or ''
    key_secret = getattr(settings, 'RAZORPAY_KEY_SECRET', '') or ''
    # Consider keys invalid only if they look like placeholders
    if not key_id or not key_secret or 'your_' in key_id.lower() or 'your_' in key_secret.lower():
        return None
    try:
        client = razorpay.Client(auth=(key_id, key_secret))
        return client
    except Exception:
        return None


def is_simulation_enabled():
    """Return True when we should simulate Razorpay interactions locally.
    - Check RAZORPAY_FORCE_SIMULATION setting first (explicit control)
    - If not set, simulate only when keys are invalid/placeholder
    """
    force_sim = getattr(settings, 'RAZORPAY_FORCE_SIMULATION', False)
    if force_sim is True:
        return True
    
    # If RAZORPAY_FORCE_SIMULATION is False, use real API (don't simulate)
    if force_sim is False:
        return False
    
    # Fallback: simulate only if client creation would fail
    client = get_razorpay_client()
    return client is None


def compute_signature(order_id: str, payment_id: str, secret: str) -> str:
    """Compute HMAC-SHA256 signature like Razorpay: hmac(order_id|payment_id, secret)"""
    payload = f"{order_id}|{payment_id}".encode('utf-8')
    return hmac.new(secret.encode('utf-8'), payload, hashlib.sha256).hexdigest()


@login_required(login_url='users:login')
def payment_gateway(request, booking_id):
    """
    Display payment gateway for booking
    """
    booking = get_object_or_404(Booking, pk=booking_id, user=request.user)
    
    if booking.status != 'pending':
        messages.warning(request, 'This booking is not pending payment.')
        return redirect('bookings:booking_detail', pk=booking_id)
    
    # Get or create payment record with required fields
    payment, created = Payment.objects.get_or_create(
        booking=booking,
        defaults={
            'amount': booking.final_amount,
            'total_amount': booking.final_amount,
            'currency': 'INR',
        }
    )
    # Update amounts in case booking was modified
    if not created:
        payment.amount = booking.final_amount
        payment.total_amount = booking.final_amount
        payment.save()
    
    if request.method == 'POST':
        form = PaymentForm(request.POST)
        if form.is_valid():
            payment.payment_method = form.cleaned_data['payment_method']
            payment.status = 'processing'
            payment.save()
            
            # Redirect to Razorpay
            return redirect('payments:razorpay_checkout', payment_id=payment.pk)
        else:
            messages.error(request, 'Error selecting payment method.')
    else:
        form = PaymentForm()
    
    context = {
        'booking': booking,
        'payment': payment,
        'form': form,
        'page_title': 'Payment',
    }
    return render(request, 'payments/payment_gateway.html', context)


@login_required(login_url='users:login')
def razorpay_checkout(request, payment_id):
    """
    Initialize Razorpay payment checkout
    """
    payment = get_object_or_404(Payment, pk=payment_id, booking__user=request.user)
    
    # Use centralized client factory to validate keys
    client = get_razorpay_client()
    simulate = is_simulation_enabled()

    if simulate:
        # Simulation mode: create a simulated order (no external API call)
        key_id = getattr(settings, 'RAZORPAY_KEY_ID', '') or ''
        razorpay_order = {
            'id': f'sim_order_{payment.pk}',
            'amount': int(payment.total_amount * 100),
        }
        payment.razorpay_order_id = razorpay_order['id']
        payment.save()

        # Map our payment method to Razorpay method (if selected)
        razorpay_method = None
        if payment.payment_method:
            method_map = {
                'credit_card': 'card',
                'debit_card': 'card',
                'upi': 'upi',
                'net_banking': 'netbanking',
                'wallet': 'wallet',
            }
            razorpay_method = method_map.get(payment.payment_method.name)

        context = {
            'payment': payment,
            'razorpay_order_id': razorpay_order['id'],
            'razorpay_key': key_id,
            'page_title': 'Checkout (Simulated)',
            'test_mode': True,
            'simulate': True,
            'razorpay_method': razorpay_method,
        }
        messages.info(request, 'Running Razorpay in simulated mode (no external requests).')
        return render(request, 'payments/razorpay_checkout.html', context)

    if client is None:
        # Test mode path when keys are not configured or invalid
        key_id = getattr(settings, 'RAZORPAY_KEY_ID', '') or ''
        razorpay_order = {
            'id': f'test_order_{payment.pk}',
            'amount': int(payment.total_amount * 100),
        }
        payment.razorpay_order_id = razorpay_order['id']
        payment.save()

        # Map our payment method to Razorpay method (if selected)
        razorpay_method = None
        if payment.payment_method:
            method_map = {
                'credit_card': 'card',
                'debit_card': 'card',
                'upi': 'upi',
                'net_banking': 'netbanking',
                'wallet': 'wallet',
            }
            razorpay_method = method_map.get(payment.payment_method.name)

        context = {
            'payment': payment,
            'razorpay_order_id': razorpay_order['id'],
            'razorpay_key': key_id,
            'page_title': 'Checkout (Test Mode)',
            'test_mode': True,
            'razorpay_method': razorpay_method,
        }
        messages.warning(request, 'Razorpay API keys are not configured or invalid. Running in test mode — no real payment will be processed.')
        return render(request, 'payments/razorpay_checkout.html', context)

    # Real client: create Razorpay order
    try:
        razorpay_order = client.order.create({
            'amount': int(payment.total_amount * 100),  # Amount in paise
            'currency': payment.currency,
            'receipt': payment.payment_id,
            'notes': {
                'booking_id': payment.booking.booking_id,
                'user_id': request.user.id,
            }
        })

        payment.razorpay_order_id = razorpay_order['id']
        payment.save()

        # Map our payment method to Razorpay method (if selected)
        razorpay_method = None
        if payment.payment_method:
            method_map = {
                'credit_card': 'card',
                'debit_card': 'card',
                'upi': 'upi',
                'net_banking': 'netbanking',
                'wallet': 'wallet',
            }
            razorpay_method = method_map.get(payment.payment_method.name)

        context = {
            'payment': payment,
            'razorpay_order_id': razorpay_order['id'],
            'razorpay_key': getattr(settings, 'RAZORPAY_KEY_ID', ''),
            'page_title': 'Checkout',
            'razorpay_method': razorpay_method,
        }
        return render(request, 'payments/razorpay_checkout.html', context)

    except Exception as e:
        # AuthenticationError or other client errors bubble here; give actionable feedback
        messages.error(request, f'Error initializing payment with Razorpay: {str(e)}')
        return redirect('payments:payment_gateway', booking_id=payment.booking.pk)


@csrf_exempt
@require_POST
def razorpay_callback(request):
    """
    Handle Razorpay payment callback
    """
    try:
        payment_id = request.POST.get('payment_id')
        razorpay_order_id = request.POST.get('razorpay_order_id')
        razorpay_payment_id = request.POST.get('razorpay_payment_id')
        razorpay_signature = request.POST.get('razorpay_signature')
        
        # Try to locate the payment record by razorpay_order_id first,
        # fall back to the local payment_id if provided.
        payment = None
        if razorpay_order_id:
            try:
                payment = Payment.objects.get(razorpay_order_id=razorpay_order_id)
            except Payment.DoesNotExist:
                payment = None

        if not payment and payment_id:
            try:
                payment = Payment.objects.get(pk=payment_id)
            except Payment.DoesNotExist:
                payment = None

        if not payment:
            # Nothing we can do without a payment record
            return JsonResponse({'status': 'error', 'message': 'Payment record not found'}, status=404)
        
        # Simulation path: test_order_/sim_order_ or global simulation enabled
        sim_enabled = is_simulation_enabled()
        if (razorpay_order_id and (str(razorpay_order_id).startswith('test_order_') or str(razorpay_order_id).startswith('sim_order_'))) or sim_enabled:
            import uuid
            # Ensure we have a payment id
            payment.razorpay_payment_id = razorpay_payment_id or f"SIMPAY{uuid.uuid4().hex[:8].upper()}"

            # Attempt to compute a realistic signature if secret available, else use placeholder
            key_secret = getattr(settings, 'RAZORPAY_KEY_SECRET', '') or ''
            if razorpay_signature:
                sig = razorpay_signature
            elif key_secret:
                sig = compute_signature(razorpay_order_id, payment.razorpay_payment_id, key_secret)
            else:
                sig = 'SIMULATED_SIGNATURE'

            payment.razorpay_signature = sig
            payment.status = 'completed'
            payment.completed_at = timezone.now()
            payment.save()

            # Update booking status
            booking = payment.booking
            booking.status = 'confirmed'
            booking.payment_method = payment.payment_method.get_name_display() if payment.payment_method else 'online'
            booking.save()
            
            # Return JSON with redirect URL so client JS can navigate the main window
            success_url = reverse('payments:payment_success', kwargs={'payment_id': payment.pk})
            messages.success(request, 'Payment completed (simulated).')
            return JsonResponse({'status': 'success', 'redirect_url': success_url})

        # Verify Razorpay signature for real orders using validated client
        client = get_razorpay_client()
        if client is None:
            messages.error(request, 'Razorpay API keys are not properly configured.')
            payment.status = 'failed'
            payment.save()
            return JsonResponse({'status': 'error', 'message': 'Razorpay keys not configured'}, status=500)

        params_dict = {
            'razorpay_order_id': razorpay_order_id,
            'razorpay_payment_id': razorpay_payment_id,
            'razorpay_signature': razorpay_signature
        }

        # This will raise SignatureVerificationError if verification fails
        client.utility.verify_payment_signature(params_dict)
        
        # Payment verified
        payment.razorpay_payment_id = razorpay_payment_id
        payment.razorpay_signature = razorpay_signature
        payment.status = 'completed'
        payment.completed_at = timezone.now()
        payment.save()

        # Update booking status
        booking = payment.booking
        booking.status = 'confirmed'
        booking.payment_method = payment.payment_method.get_name_display() if payment.payment_method else 'online'
        booking.save()

        success_url = reverse('payments:payment_success', kwargs={'payment_id': payment.pk})
        messages.success(request, 'Payment completed successfully.')
        return JsonResponse({'status': 'success', 'redirect_url': success_url})
    
    except SignatureVerificationError:
        messages.error(request, 'Payment verification failed: Invalid signature.')
        try:
            payment.status = 'failed'
            payment.save()
        except:
            pass
        return JsonResponse({'status': 'error', 'message': 'Invalid signature'}, status=400)
    except Payment.DoesNotExist:
        return JsonResponse({'status': 'error', 'message': 'Payment record not found'}, status=404)
    except Exception as e:
        messages.error(request, f'Payment processing error: {str(e)}')
        try:
            payment.status = 'failed'
            payment.save()
        except:
            pass
        return JsonResponse({'status': 'error', 'message': str(e)}, status=400)


@login_required(login_url='users:login')
def payment_success(request, payment_id):
    """
    Display payment success message
    """
    payment = get_object_or_404(Payment, pk=payment_id, booking__user=request.user)
    
    context = {
        'payment': payment,
        'page_title': 'Payment Successful',
    }
    return render(request, 'payments/payment_success.html', context)


@login_required(login_url='users:login')
def payment_failed(request, payment_id):
    """
    Display payment failed message and option to retry
    """
    payment = get_object_or_404(Payment, pk=payment_id, booking__user=request.user)
    
    context = {
        'payment': payment,
        'page_title': 'Payment Failed',
    }
    return render(request, 'payments/payment_failed.html', context)


@login_required(login_url='users:login')
def retry_payment(request, payment_id):
    """
    Retry a failed payment by resetting payment status and redirecting to checkout
    """
    payment = get_object_or_404(Payment, pk=payment_id, booking__user=request.user)
    
    # Only allow retry for failed payments
    if payment.status not in ['failed', 'pending']:
        messages.warning(request, 'This payment cannot be retried.')
        return redirect('bookings:booking_detail', pk=payment.booking.pk)
    
    # Reset payment status to allow re-attempt
    payment.status = 'pending'
    payment.razorpay_payment_id = None
    payment.razorpay_signature = None
    payment.razorpay_order_id = None
    payment.completed_at = None
    payment.save()
    
    messages.info(request, f'Retrying payment of ₹{payment.total_amount}...')
    return redirect('payments:razorpay_checkout', payment_id=payment.pk)


@login_required(login_url='users:login')
def simulate_payment(request, payment_id):
    """
    Debug-only: simulate successful payment for a payment record (marks completed)
    """
    # Only allow simulation in DEBUG mode
    if not getattr(settings, 'DEBUG', False):
        return HttpResponseForbidden('Simulation not allowed in production')

    payment = get_object_or_404(Payment, pk=payment_id, booking__user=request.user)

    # Mark payment as completed
    payment.razorpay_payment_id = f"SIMPAY{uuid.uuid4().hex[:8].upper()}"
    payment.razorpay_signature = 'SIMULATED_SIGNATURE'
    payment.status = 'completed'
    payment.completed_at = timezone.now()
    payment.save()

    # Update booking
    booking = payment.booking
    booking.status = 'confirmed'
    booking.payment_method = payment.payment_method.get_name_display() if payment.payment_method else 'online'
    booking.save()

    messages.success(request, f'Payment of ₹{payment.total_amount} simulated as successful.')
    return redirect('payments:payment_success', payment_id=payment.pk)


@login_required(login_url='users:login')
def invoice_view(request, payment_id):
    """
    Display and download invoice
    """
    payment = get_object_or_404(Payment, pk=payment_id, booking__user=request.user)
    
    try:
        invoice = Invoice.objects.get(payment=payment)
    except Invoice.DoesNotExist:
        messages.error(request, 'Invoice not available.')
        return redirect('bookings:booking_detail', pk=payment.booking.pk)
    
    context = {
        'payment': payment,
        'invoice': invoice,
        'page_title': f'Invoice #{invoice.invoice_id}',
    }
    return render(request, 'payments/invoice.html', context)
