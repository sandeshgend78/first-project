"""
Views for Bookings app
- Create bookings
- View booking history
- Download tickets
- Cancel bookings
"""

from django.shortcuts import render, get_object_or_404, redirect
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_http_methods
from django.contrib import messages
from django.http import FileResponse, JsonResponse, Http404
from .models import Booking, Ticket, BookingCancellation
from .forms import BookingForm, BookingCancellationForm
from theatres.models import Show, Seat
from payments.models import Payment
from decimal import Decimal
import os


@login_required(login_url='users:login')
@require_http_methods(["POST"])
def create_booking(request):
    """
    Create a new booking with selected seats
    """
    show_id = request.POST.get('show_id')
    seat_ids = request.POST.getlist('seats')
    discount = Decimal(request.POST.get('discount', 0))
    
    if not show_id or not seat_ids:
        messages.error(request, 'Please select a show and at least one seat.')
        return redirect('movies:movie_list')
    
    show = get_object_or_404(Show, id=show_id)
    seats = Seat.objects.filter(id__in=seat_ids)
    
    # Calculate total amount using Decimal for all calculations
    total_amount = sum((seat.base_price for seat in seats), Decimal('0'))
    tax = total_amount * Decimal('0.05')  # 5% tax
    final_amount = total_amount + tax - discount
    
    # Create booking
    booking = Booking.objects.create(
        user=request.user,
        show=show,
        total_amount=total_amount,
        discount_amount=discount,
        final_amount=final_amount,
        status='pending'
    )
    
    # Create tickets for each seat
    seat_count = len(seats)
    for seat in seats:
        ticket = Ticket.objects.create(
            booking=booking,
            show=show,
            seat=seat,
            base_price=seat.base_price,
            tax=tax / Decimal(seat_count),
            final_price=(total_amount + tax) / Decimal(seat_count) - (discount / Decimal(seat_count))
        )
    
    messages.success(request, f'Booking created successfully! Booking ID: {booking.booking_id}')
    # Redirect to the payments app's payment gateway for this booking
    return redirect('payments:payment_gateway', booking_id=booking.pk)


@login_required(login_url='users:login')
def booking_detail(request, pk):
    """
    Display detailed information about a booking
    """
    booking = get_object_or_404(Booking, pk=pk, user=request.user)
    tickets = booking.tickets.all()
    payment = Payment.objects.filter(booking=booking).first()
    
    context = {
        'booking': booking,
        'tickets': tickets,
        'payment': payment,
        'page_title': f'Booking Details - {booking.booking_id}',
    }
    return render(request, 'bookings/booking_detail.html', context)


@login_required(login_url='users:login')
def booking_list(request):
    """
    Display all bookings for the logged-in user
    """
    bookings = Booking.objects.filter(user=request.user).order_by('-created_at')
    
    context = {
        'bookings': bookings,
        'page_title': 'My Bookings',
    }
    return render(request, 'bookings/booking_list.html', context)


@login_required(login_url='users:login')
@require_http_methods(["GET"])
def download_ticket(request, ticket_id):
    """
    Download ticket as PDF with QR code
    """
    # Try lookup by ticket_id field (likely a UUID or custom string). If that fails
    # and the provided identifier is numeric, fall back to primary key lookup so
    # legacy numeric links (e.g. /ticket/14/download/) keep working.
    ticket = Ticket.objects.filter(ticket_id=ticket_id, booking__user=request.user).first()
    if not ticket:
        if str(ticket_id).isdigit():
            ticket = get_object_or_404(Ticket, pk=int(ticket_id), booking__user=request.user)
        else:
            raise Http404('No Ticket matches the given query.')

    if ticket.qr_code:
        response = FileResponse(
            open(ticket.qr_code.path, 'rb'),
            content_type='image/png'
        )
        response['Content-Disposition'] = f'attachment; filename="ticket_{ticket.ticket_id}.png"'
        return response
    
    messages.error(request, 'Ticket QR code not available.')
    return redirect('bookings:booking_detail', pk=ticket.booking.pk)


@login_required(login_url='users:login')
@require_http_methods(["GET", "POST"])
def cancel_booking(request, pk):
    """
    Cancel a booking and process refund
    """
    booking = get_object_or_404(Booking, pk=pk, user=request.user)
    
    # Check if booking can be cancelled
    if booking.status != 'confirmed':
        messages.error(request, 'This booking cannot be cancelled.')
        return redirect('bookings:booking_detail', pk=booking.pk)
    
    if request.method == 'POST':
        form = BookingCancellationForm(request.POST)
        if form.is_valid():
            cancellation = form.save(commit=False)
            cancellation.booking = booking
            cancellation.cancelled_by = request.user
            
            # Calculate refund
            cancellation.refund_amount = booking.final_amount - cancellation.cancellation_charges
            cancellation.save()
            
            # Update booking status
            booking.status = 'cancelled'
            booking.save()
            
            messages.success(request, f'Booking cancelled. Refund: {cancellation.refund_amount}')
            return redirect('bookings:booking_list')
        else:
            messages.error(request, 'Error processing cancellation.')
    else:
        form = BookingCancellationForm()
    
    context = {
        'form': form,
        'booking': booking,
        'page_title': 'Cancel Booking',
    }
    return render(request, 'bookings/cancel_booking.html', context)


@login_required(login_url='users:login')
@require_http_methods(["GET"])
def booking_confirmation(request, pk):
    """
    Display booking confirmation after successful payment
    """
    booking = get_object_or_404(Booking, pk=pk, user=request.user)
    payment = Payment.objects.filter(booking=booking, status='completed').first()
    
    if not payment:
        messages.warning(request, 'Payment not confirmed yet.')
        return redirect('bookings:booking_detail', pk=booking.pk)
    
    context = {
        'booking': booking,
        'payment': payment,
        'page_title': 'Booking Confirmed',
    }
    return render(request, 'bookings/booking_confirmation.html', context)
